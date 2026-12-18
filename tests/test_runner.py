import os
import shlex
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, Literal, Optional, cast
from unittest.mock import MagicMock, Mock

import pytest
from throng import AbstractManager
from throng.abstracts.results import SimpleRunResult
from throng.errors import (
    CannotInstallDependencyError,
    NotSuccessfulRunError,
    PreparationCommandFailedError,
)

from throngtest.protocol import Request, WorkerError, encode
from throngtest.runner import (
    Runner,
    backend_error,
    build_jobs,
    build_requests,
    control_exception,
    coverage_command,
    coverage_environment_needed,
    finished_tests,
    interpret_result,
    python_environment,
    relocate,
    relocate_path_value,
    replay,
    replay_collect_reports,
    replay_nested_errors,
    select_manager,
    worker_arguments,
    worker_command,
)
from throngtest.settings import ARGUMENTS, Settings
from throngtest.xdist import NESTED, NESTED_DIST


@pytest.fixture(autouse=True)
def passthrough_preparation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep fake-manager tests focused on dispatch, not preparation wrapping."""
    monkeypatch.setattr(
        'throngtest.runner.PreparationManager', lambda manager, _preparation: manager
    )


def test_relocate_paths(tmp_path: Path) -> None:
    """Relocate project paths while preserving node selectors and unrelated arguments.

    A file named '2' exposes accidental relocation of --isolates=2. The long
    preparation value checks that command text is not treated as a filesystem path.
    """
    root = tmp_path / 'project'
    root.mkdir()
    test = root / 'test.py'
    test.touch()
    assert relocate('--rootdir=' + str(root), root, tmp_path, root) == '--rootdir=.'
    assert (
        relocate(str(test) + '::test_a[x y]', root, tmp_path, root)
        == 'test.py::test_a[x y]'
    )
    assert relocate('project/test.py', root, tmp_path, root) == 'test.py'
    outside = tmp_path / 'outside'
    outside.mkdir()
    assert (
        relocate('../project/test.py::test_a[x y]', root, outside, root)
        == 'test.py::test_a[x y]'
    )
    assert relocate(str(tmp_path), root, root, root) == str(tmp_path)
    assert relocate('-x', root, root, root) == '-x'
    assert relocate('', root, root, root) == ''
    assert relocate('missing', root, tmp_path, root) == 'missing'
    child = root / 'subdir'
    child.mkdir()
    (child / '2').touch()
    assert relocate('--isolates=2', root, child, root) == '--isolates=2'
    assert relocate('--tests-per-shard=2', root, child, root) == '--tests-per-shard=2'
    preparation = '--preparation=["echo ' + 'long command ' * 100 + '"]'
    assert relocate(preparation, root, tmp_path, root) == preparation


@pytest.mark.parametrize(
    'option',
    [
        '--isolates',
        '--backend',
        '--distribution',
        '--python',
        '--exclude',
        '--preparation',
        '--packages',
        '-k',
        '-m',
        '--marker',
    ],
)
def test_worker_arguments_preserve_unprefixed_option_values(
    pytester: pytest.Pytester, tmp_path: Path, option: str
) -> None:
    """Keep isolate option values intact with both CLI argument spellings.

    A same-named file in the invocation directory would trigger path rewriting
    if a value were mistaken for a test path during worker dispatch.
    """
    root = tmp_path / 'project'
    invocation = root / 'subdirectory'
    invocation.mkdir(parents=True)
    (invocation / 'value').touch()
    config = pytester.parseconfig('--isolates=0')
    for arguments in ([option, 'value'], [f'{option}=value']):
        config.stash[ARGUMENTS] = arguments
        assert (
            worker_arguments(config, root, invocation, Path())[: len(arguments)]
            == arguments
        )


def test_python_environment_prefers_configured_interpreter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Put the configured interpreter's scripts directory first in PATH."""
    scripts = tmp_path / 'venv' / 'bin'
    scripts.mkdir(parents=True)
    executable = scripts / 'python'
    executable.touch()
    monkeypatch.setenv('PATH', '/elsewhere')
    with python_environment(str(executable)):
        assert os.environ['PATH'].split(os.pathsep)[:2] == [str(scripts), '/elsewhere']
    assert os.environ['PATH'] == '/elsewhere'


@pytest.mark.parametrize('empty', [False, True])
def test_python_environment_restores_absent_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, empty: bool
) -> None:
    """Do not introduce an empty PATH component when the original is absent."""
    scripts = tmp_path / 'venv' / 'bin'
    scripts.mkdir(parents=True)
    executable = scripts / 'python'
    executable.touch()
    if empty:
        monkeypatch.setenv('PATH', '')
    else:
        monkeypatch.delenv('PATH', raising=False)
    with python_environment(str(executable)):
        assert os.environ['PATH'] == str(scripts)
    assert ('PATH' not in os.environ) if not empty else (os.environ['PATH'] == '')


@pytest.mark.parametrize('python', ['python', '/missing/scripts/python'])
def test_python_environment_ignores_unusable_paths(
    monkeypatch: pytest.MonkeyPatch, python: str
) -> None:
    """Leave PATH alone for relative executables and missing directories."""
    monkeypatch.setenv('PATH', '/elsewhere')
    with python_environment(python):
        assert os.environ['PATH'] == '/elsewhere'
    assert os.environ['PATH'] == '/elsewhere'


def test_python_environment_restores_path_on_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Restore PATH even when the pool body raises."""
    scripts = tmp_path / 'venv' / 'bin'
    scripts.mkdir(parents=True)
    monkeypatch.setenv('PATH', '/elsewhere')
    with pytest.raises(RuntimeError, match='stop'), python_environment(
        str(scripts / 'python')
    ):
        raise RuntimeError('stop')
    assert os.environ['PATH'] == '/elsewhere'


def test_worker_arguments_remove_controller_only_tests_per_shard(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Replace the controller-only option with a neutral barrier for older workers."""
    config = pytester.parseconfig('--isolates=0')
    config.stash[ARGUMENTS] = [
        '--tests-per-shard',
        '5',
        '--tests-per-shard=6',
        'test.py',
    ]
    assert worker_arguments(config, tmp_path, tmp_path, Path()) == [
        '-o',
        'addopts=',
        '-o',
        'addopts=',
        'test.py',
        '--rootdir',
        '.',
    ]


def test_worker_arguments_insert_service_options_before_separator(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Keep --rootdir before the separator and preserve all positional arguments."""
    config = pytester.parseconfig('--isolates=0')
    config.stash[ARGUMENTS] = [
        '--',
        '--tests-per-shard=5.py',
        '--tests-per-shard',
        '5',
        'test.py',
    ]
    assert worker_arguments(config, tmp_path, tmp_path, Path()) == [
        '--rootdir',
        '.',
        '--',
        '--tests-per-shard=5.py',
        '--tests-per-shard',
        '5',
        'test.py',
    ]


def test_worker_arguments_do_not_consume_options_as_optional_cov_values(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Treat the next option as a separate argument when --cov has no value."""
    config = pytester.parseconfig('--isolates=0')
    config.stash[ARGUMENTS] = ['--cov', '--tests-per-shard=5', 'test.py']
    assert worker_arguments(config, tmp_path, tmp_path, Path()) == [
        '--cov',
        '-o',
        'addopts=',
        'test.py',
        '--rootdir',
        '.',
    ]
    config.stash[ARGUMENTS] = ['--cov', '--', '--tests-per-shard=5.py']
    assert worker_arguments(config, tmp_path, tmp_path, Path()) == [
        '--cov',
        '--rootdir',
        '.',
        '--',
        '--tests-per-shard=5.py',
    ]
    config.stash[ARGUMENTS] = ['--cov', 'pkg', 'test.py']
    assert worker_arguments(config, tmp_path, tmp_path, Path()) == [
        '--cov',
        'pkg',
        'test.py',
        '--rootdir',
        '.',
    ]


def test_worker_arguments_relocate_path_option_values(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Relocate absolute ignore/confcutdir/coverage paths but not opaque values."""
    root = tmp_path / 'project'
    root.mkdir()
    target = root / 'test_bad.py'
    target.touch()
    config = pytester.parseconfig('--isolates=0')
    config.stash[ARGUMENTS] = [
        '--ignore',
        str(target),
        '--ignore=' + str(target),
        '--ignore-glob',
        str(root / 'test_*.py'),
        '--ignore-glob=relative/*.py',
        '--confcutdir',
        str(root),
        '--cov',
        str(root),
        '-m',
        'slow',
    ]
    arguments = worker_arguments(config, root, tmp_path, Path())
    assert str(root) not in arguments
    assert 'test_*.py' in ' '.join(arguments)
    assert '--ignore-glob=relative/*.py' in arguments
    assert arguments[arguments.index('-m') + 1] == 'slow'


def test_worker_arguments_relocate_attached_config_and_outside_paths(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Relocate attached -c paths and retain path values outside the project root."""
    root = tmp_path / 'project'
    root.mkdir()
    config_file = root / 'pytest.ini'
    config_file.touch()
    outside = tmp_path / 'outside.ini'
    outside.touch()
    config = pytester.parseconfig('--isolates=0')
    config.stash[ARGUMENTS] = [
        '-c' + str(config_file),
        '--confcutdir',
        'outside.ini',
        '--ignore',
        str(outside),
    ]
    arguments = worker_arguments(config, root, tmp_path, Path())
    expected_outside = os.path.join('..', 'outside.ini')
    assert '-cpytest.ini' in arguments
    assert arguments[arguments.index('--confcutdir') + 1] == expected_outside
    assert arguments[arguments.index('--ignore') + 1] == str(outside)
    assert relocate_path_value('--ignore', str(outside), root, tmp_path, root) == str(
        outside
    )
    assert (
        relocate_path_value('--confcutdir', 'outside.ini', root, tmp_path, root)
        == expected_outside
    )


def test_build_requests_describes_each_shard() -> None:
    """Create one request per shard with stable indices and unique markers."""
    requests = build_requests(
        ['-k', 'value'],
        'fingerprint',
        3,
        'files',
        Path('sub dir'),
        ['provider'],
        {'provider': 'target'},
        {'provider': {'value': 1}},
    )
    assert [request.command for request in requests] == [0, 1, 2]
    assert [request.commands for request in requests] == [3, 3, 3]
    assert len({request.marker for request in requests}) == 3
    assert all(request.distribution == 'files' for request in requests)
    assert all(request.directory == 'sub dir' for request in requests)
    assert all(request.coverage_agents == ['provider'] for request in requests)


def test_build_jobs_uses_one_isolate_per_shard() -> None:
    """Keep pytest and coverage export in one pool task."""
    requests = build_requests([], None, 2, 'tests', Path(), None, None, None)
    jobs = build_jobs(requests, 'python', coverage=False)
    assert len(jobs) == 2
    assert all(len(job) == 1 for job in jobs)
    assert jobs[0][0] == worker_command('python', requests[0])
    assert 'from throngtest.worker import main' in jobs[1][0]
    assert shlex.split(jobs[1][0])[-1] == requests[1].pack()

    with_coverage = build_jobs(requests, 'python', coverage=True)
    assert all(len(job) == 2 for job in with_coverage)
    assert with_coverage[0][1] == coverage_command('python', requests[0])
    assert 'from throngtest.coverage_transport import export' in with_coverage[1][1]


def test_select_manager_supports_legacy_backend_alias() -> None:
    """Map the old temporary_directory name onto directories for one release."""
    local = MagicMock()
    directories = MagicMock()
    managers = cast(
        Dict[str, AbstractManager], {'local': local, 'directories': directories}
    )
    assert select_manager(managers, 'local') is local
    assert select_manager(managers, 'directories') is directories
    assert select_manager(managers, 'temporary_directory') is directories
    with pytest.raises(pytest.UsageError, match='unknown backend'):
        select_manager(managers, 'missing')


@pytest.mark.parametrize(
    ('shared', 'enabled', 'expected'),
    [
        (False, [], False),
        (False, ['external'], True),
        (True, [], False),
        (True, ['external'], False),
        (True, ['pytest_cov'], True),
        (True, ['pytest_cov', 'external'], True),
    ],
)
def test_coverage_environment_needed(
    shared: bool, enabled: List[str], expected: bool
) -> None:
    """Clean the environment unless process-startup coverage is the only collector."""
    assert coverage_environment_needed(shared, enabled) is expected


def test_backend_error_reports_generic_shard_failure() -> None:
    """Keep the backend name and shard number visible for arbitrary failures."""
    settings = Settings(_sources=[])
    settings.backend = 'probe'
    failure = RuntimeError('connection lost')
    error = backend_error(failure, 'executing shard', 2, settings)
    assert 'shard 3 (backend=probe): executing shard failed' in str(error)
    assert 'connection lost' in str(error)
    assert 'technical: RuntimeError' in str(error)


def test_backend_error_formats_grouped_cleanup_errors() -> None:
    """Expand ExceptionGroup-like sub-exceptions and omit a shard number."""

    class GroupError(Exception):
        def __init__(self) -> None:
            super().__init__('cleanup group')
            self.exceptions = (RuntimeError('cleanup failed'),)

    settings = Settings(_sources=[])
    error = backend_error(GroupError(), 'releasing pool', None, settings)
    message = str(error)
    assert 'pool (backend=directories): releasing pool failed' in message
    assert 'cleanup group' in message
    assert '  cleanup failed' in message
    assert 'technical: GroupError -> RuntimeError' in message
    assert 'shard ' not in message


def test_backend_error_infers_installation_stage() -> None:
    """Name installation failures before generic shard execution."""
    settings = Settings(_sources=[])
    error = backend_error(
        CannotInstallDependencyError('broken', SimpleRunResult(False, 4)),
        'executing shard',
        1,
        settings,
    )
    assert (
        'shard 2 (backend=directories): isolate preparation failed while installing packages'
        in str(error)
    )
    assert (
        'throngtest installs these packages in each isolate: pytest, throngtest'
        in str(error)
    )
    assert 'command exit code: 4' in str(error)


def test_backend_error_infers_preparation_stage() -> None:
    """Extract the failing preparation command output from its cause chain."""
    settings = Settings(_sources=[])
    failure = PreparationCommandFailedError(
        'Failed to execute the isolate preparation commands.'
    )
    failure.__cause__ = NotSuccessfulRunError(
        'Command failed.', SimpleRunResult(False, 9, 'out', 'err')
    )
    error = backend_error(failure, 'executing shard', 0, settings)
    message = str(error)
    assert (
        'shard 1 (backend=directories): isolate preparation failed while running preparation commands'
        in message
    )
    assert 'Command failed.' in message
    assert 'command exit code: 9' in message
    assert 'command stdout:\n  out' in message
    assert 'command stderr:\n  err' in message


def test_interpret_result_strips_protocol_and_preserves_output() -> None:
    """Remove only the encoded response line and combine stdout with stderr."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    data = {'version': 1, 'exitcode': 0, 'finished': ['test.py::test_a'], 'reports': []}
    result = SimpleNamespace(
        stdout='before\n\nmarker:' + encode(data) + '\nafter\n',
        stderr='stderr diagnostic',
        returncode=0,
    )
    response = interpret_result(request, [result], Path.cwd())
    assert response['exitcode'] == 0
    assert response['output'] == 'before\nafter\nstderr diagnostic'


def test_interpret_result_rejects_exit_code_mismatch() -> None:
    """Reject a worker response whose exit code contradicts the process status."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    result = SimpleNamespace(
        stdout='marker:' + encode({'version': 1, 'exitcode': 0}),
        stderr='diagnostic',
        returncode=1,
    )
    with pytest.raises(WorkerError, match='exit code does not match'):
        interpret_result(request, [result], Path.cwd())


def test_interpret_result_reports_generic_worker_failure() -> None:
    """Report a non-collection worker failure without a collection diagnostic."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    data = {'version': 1, 'exitcode': 4, 'error': 'boom'}
    result = SimpleNamespace(stdout='marker:' + encode(data), stderr='', returncode=4)
    with pytest.raises(WorkerError, match='worker exited with code 4: boom'):
        interpret_result(request, [result], Path.cwd())


def test_interpret_result_collection_diagnostic_retains_output_without_payload() -> (
    None
):
    """Show collection changes and process output without exposing the encoded response."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    data: Dict[str, object] = {
        'version': 1,
        'exitcode': 4,
        'collection': ['test.py::new'],
    }
    result = SimpleNamespace(
        stdout='before\n\nmarker:' + encode(data) + '\nafter\n',
        stderr='stderr diagnostic',
        returncode=4,
    )
    with pytest.raises(WorkerError) as caught:
        interpret_result(request, [result], Path.cwd(), nodeids=['test.py::old'])
    diagnostic = str(caught.value)
    assert caught.value.exitcode == 3
    assert 'controller: 1 selected tests\nisolate: 1 selected tests' in diagnostic
    assert '-test.py::old\n+test.py::new' in diagnostic
    assert 'stdout:\nbefore\nafter\n' in diagnostic
    assert 'stderr diagnostic' in diagnostic
    assert 'marker:' not in diagnostic
    assert encode(data) not in diagnostic


@pytest.mark.parametrize('collection', ['not a list', [42]])
def test_interpret_result_rejects_malformed_collection(collection: object) -> None:
    """Reject worker collection data that is not a list of string identifiers."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    result = SimpleNamespace(
        stdout='marker:'
        + encode({'version': 1, 'exitcode': 4, 'collection': collection}),
        stderr='',
        returncode=4,
    )
    with pytest.raises(WorkerError, match='malformed test collection'):
        interpret_result(request, [result], Path.cwd())


def test_interpret_result_requires_a_result() -> None:
    """Reject an empty pool result instead of reporting a missing response."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    with pytest.raises(WorkerError, match='no command result'):
        interpret_result(request, [], Path.cwd())


def test_interpret_result_coverage_requires_export_result() -> None:
    """Require a coverage export task whenever coverage is active."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.', ['provider'])
    result = SimpleNamespace(
        stdout='marker:' + encode({'version': 1, 'exitcode': 0}),
        stderr='',
        returncode=0,
    )
    with pytest.raises(WorkerError, match='did not return coverage data'):
        interpret_result(request, [result], Path.cwd())


def test_interpret_result_rejects_missing_coverage_payload() -> None:
    """Report an export command that exited successfully without a payload."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.', ['provider'])
    results = [
        SimpleNamespace(
            stdout='marker:' + encode({'version': 1, 'exitcode': 0}),
            stderr='',
            returncode=0,
        ),
        SimpleNamespace(stdout='', stderr='', returncode=0),
    ]
    with pytest.raises(WorkerError, match='did not return coverage data'):
        interpret_result(request, results, Path.cwd())


def test_runner_stops_on_controller_collection_errors(
    pytester: pytest.Pytester,
) -> None:
    """Interrupt before dispatch when controller collection already failed."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.testsfailed = 1
    settings = Settings(_sources=[])
    settings.isolates = 1
    with pytest.raises(session.Interrupted, match='errors during collection'):
        Runner(settings).pytest_runtestloop(session)


@pytest.mark.parametrize('collect_only', [False, True])
def test_runner_returns_without_work(
    pytester: pytest.Pytester, collect_only: bool
) -> None:
    """Return immediately for collect-only sessions or an empty item list."""
    config = (
        pytester.parseconfigure('--collect-only')
        if collect_only
        else pytester.parseconfigure()
    )
    session = pytest.Session.from_config(config)
    if not collect_only:
        session.items = []
    settings = Settings(_sources=[])
    settings.isolates = 1
    assert Runner(settings).pytest_runtestloop(session) is True


def test_runner_reports_header() -> None:
    """Show pool size and the configured shard target in the session header."""
    settings = Settings(_sources=[])
    settings.isolates = 3
    settings.tests_per_shard = 7
    header = Runner(settings).pytest_report_header()
    assert '3 isolates' in header
    assert 'tests_per_shard=7,' in header
    assert 'backend=directories' in header


def test_runner_header_shows_automatic_shard_sizing() -> None:
    """Mark the unknown pre-collection shard count as automatic."""
    settings = Settings(_sources=[])
    settings.isolates = 3
    assert 'tests_per_shard=auto,' in Runner(settings).pytest_report_header()


def report_data(
    when: Literal['setup', 'call', 'teardown'],
    outcome: Literal['passed', 'failed', 'skipped'] = 'passed',
    nodeid: str = 'test.py::test_a',
) -> Dict[str, object]:
    report = pytest.TestReport(
        nodeid, ('test.py', 0, 'test_a'), {}, outcome, None, when
    )
    return report._to_json()


@pytest.fixture
def session(pytester: pytest.Pytester) -> pytest.Session:
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    # Exercise real pytest report serialization, without terminal session state.
    config.pluginmanager.unregister(name='terminalreporter')
    return session


@pytest.mark.parametrize('checked', [False, True])
@pytest.mark.parametrize(
    ('change', 'message'),
    [
        ({'finished': None}, 'malformed reports'),
        ({'reports': None}, 'malformed reports'),
        ({'finished': []}, 'exactly once'),
        ({'finished': ['other']}, 'exactly once'),
        ({'reports': [None]}, 'malformed test report'),
        (
            {'reports': [dict(report_data('call'), nodeid='other')]},
            'unexpected test report',
        ),
        ({'reports': [report_data('call')]}, 'incomplete set'),
        ({'reports': [report_data('teardown')]}, 'incomplete test phases'),
        (
            {
                'reports': [
                    report_data('setup'),
                    report_data('call'),
                    report_data('teardown'),
                    report_data('setup'),
                ]
            },
            'unterminated',
        ),
        ({'exitcode': 1}, 'without reporting a test failure'),
    ],
)
def test_corrupted_or_incomplete_reports_never_pass(
    session: pytest.Session, change: Dict[str, object], message: str, checked: bool
) -> None:
    """Reject corrupted results regardless of whether fingerprints are checked.

    Each case alters one field in an otherwise complete result. Reports use
    pytest's own JSON representation, with its report-type discriminator added
    explicitly so deserialization reaches the intended consistency check.
    """
    data: Dict[str, object] = {
        'exitcode': 0,
        'finished': ['test.py::test_a'],
        'assigned': ['test.py::test_a'],
        'reports': [report_data('setup'), report_data('call'), report_data('teardown')],
    }
    data.update(change)
    # _to_json is the payload before pytest adds its discriminator.
    for report in cast(List[object], data['reports'] or []):
        if isinstance(report, dict):
            report['$report_type'] = 'TestReport'
    with pytest.raises(WorkerError, match=message):
        replay(session, data, ['test.py::test_a'] if checked else None)


def test_collect_reports_are_replayed_once(session: pytest.Session) -> None:
    """Count a worker collection error once across repeated shard reports."""
    report = pytest.CollectReport('test.py', 'failed', 'collection boom', None)
    data = report._to_json()
    data['$report_type'] = 'CollectReport'
    duplicate = dict(data, longrepr='collection boom from another copy')
    replay_collect_reports(session, {'collect_reports': [data, duplicate]}, Counter())
    assert session.testsfailed == 1


def test_legacy_collection_error_text_is_counted(session: pytest.Session) -> None:
    """Keep a fallback for workers that only return the raw error string."""
    replay_collect_reports(session, {'error': 'collection boom'}, Counter())
    assert session.testsfailed == 1


def test_collect_reports_preserve_duplicate_occurrences(
    session: pytest.Session,
) -> None:
    """Replay both occurrences when duplicate node IDs are intentional."""
    report = pytest.CollectReport('test.py', 'failed', 'collection boom', None)
    data = report._to_json()
    data['$report_type'] = 'CollectReport'
    replay_collect_reports(
        session, {'collect_reports': [data, data]}, Counter(), preserve_duplicates=True
    )
    assert session.testsfailed == 2


def test_collect_reports_stop_at_preserved_baseline(session: pytest.Session) -> None:
    """Do not replay more duplicates than the controller has already counted."""
    report = pytest.CollectReport('test.py', 'failed', 'collection boom', None)
    data = report._to_json()
    data['$report_type'] = 'CollectReport'
    seen = Counter({repr(('test.py', 'failed')): 1})
    replay_collect_reports(
        session, {'collect_reports': [data, data]}, seen, preserve_duplicates=True
    )
    assert session.testsfailed == 1


def test_nested_errors_are_forwarded_without_terminal_reporter(
    session: pytest.Session, capsys: pytest.CaptureFixture[str]
) -> None:
    """Print recovered xdist node failures when the terminal reporter is absent."""
    replay_nested_errors(session, {'nested_errors': ['node failed\n']})
    assert 'node failed' in capsys.readouterr().out


def test_nested_errors_use_terminal_writer() -> None:
    """Print recovered xdist node failures through the terminal writer when present."""
    writer = Mock()
    session = cast(
        pytest.Session,
        SimpleNamespace(
            config=SimpleNamespace(
                pluginmanager=SimpleNamespace(hasplugin=lambda _name: True),
                get_terminal_writer=lambda: writer,
            )
        ),
    )
    replay_nested_errors(session, {'nested_errors': ['node failed']})
    writer.write.assert_called_once_with('node failed')


def test_output_is_forwarded_without_terminal_reporter(
    session: pytest.Session, capsys: pytest.CaptureFixture[str]
) -> None:
    """Forward worker output when the terminal reporter is absent."""
    reports = [report_data('setup'), report_data('call'), report_data('teardown')]
    for report in reports:
        report['$report_type'] = 'TestReport'
    replay(
        session,
        {
            'exitcode': 0,
            'finished': ['test.py::test_a'],
            'assigned': ['test.py::test_a'],
            'reports': reports,
            'output': 'plain output',
        },
        ['test.py::test_a'],
    )
    assert 'plain output' in capsys.readouterr().out


def test_collect_reports_skip_controller_duplicate(session: pytest.Session) -> None:
    """Do not count a worker copy of a controller collection error again."""
    report = pytest.CollectReport('test.py', 'failed', 'collection boom', None)
    data = report._to_json()
    data['$report_type'] = 'CollectReport'
    seen = Counter({repr(('test.py', 'failed')): 1})
    replay_collect_reports(session, {'collect_reports': [data]}, seen)
    assert session.testsfailed == 0
    assert seen[repr(('test.py', 'failed'))] == 1


def test_replay_accepts_missing_assignment_for_interrupt(
    session: pytest.Session,
) -> None:
    """Treat a missing assignment as an interrupted, empty shard."""
    replay(session, {'exitcode': 2, 'finished': [], 'reports': []}, None)


def test_collect_report_replay_rejects_malformed_data(session: pytest.Session) -> None:
    """Reject malformed and unexpected collection reports."""
    with pytest.raises(WorkerError, match='malformed collection report'):
        replay_collect_reports(session, {'collect_reports': [42]}, Counter())
    with pytest.raises(WorkerError, match='unexpected collection report'):
        replay_collect_reports(
            session, {'collect_reports': [{'nodeid': 'x'}]}, Counter()
        )


def test_collect_report_fallback_uses_terminal_writer() -> None:
    """Write raw legacy collection errors to the terminal when available."""
    writer = Mock()
    session = cast(
        pytest.Session,
        SimpleNamespace(
            testsfailed=0,
            config=SimpleNamespace(
                pluginmanager=SimpleNamespace(hasplugin=lambda _name: True),
                get_terminal_writer=lambda: writer,
            ),
        ),
    )
    replay_collect_reports(session, {'error': 'collection boom'}, Counter())
    writer.write.assert_called_once_with('collection boom')


def test_finished_tests_allow_empty_collection_error(session: pytest.Session) -> None:
    """Accept an empty completion list when the worker only reported a collection error."""
    assert (
        finished_tests(
            session, {'exitcode': 1, 'finished': []}, ['test.py::test_a'], False, True
        )
        == []
    )


def test_finished_tests_allow_interrupted_prefix(session: pytest.Session) -> None:
    """Accept the reports produced before an interrupt."""
    assert finished_tests(
        session,
        {'exitcode': 2, 'finished': ['test.py::test_a']},
        ['test.py::test_a', 'test.py::test_b'],
        False,
    ) == ['test.py::test_a']


def test_finished_tests_reject_nonprefix_interrupt(session: pytest.Session) -> None:
    """Reject an interrupted result that skipped an earlier assigned test."""
    with pytest.raises(WorkerError, match='exactly once'):
        finished_tests(
            session,
            {'exitcode': 2, 'finished': ['test.py::test_b']},
            ['test.py::test_a', 'test.py::test_b'],
            False,
        )


def test_runner_rejects_duplicate_nodeids_with_nested_scheduler(
    pytester: pytest.Pytester,
) -> None:
    """Reject collapsing xdist schedulers before dispatching duplicate IDs."""
    config = pytester.parseconfigure()
    config.stash[NESTED] = True
    config.stash[NESTED_DIST] = 'loadfile'
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))] * 2
    settings = Settings(_sources=[])
    settings.isolates = 1
    with pytest.raises(pytest.UsageError, match='keep-duplicates'):
        Runner(settings).pytest_runtestloop(session)


def test_replay_handles_warning_output_and_parallel_crash(
    session: pytest.Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover warning forwarding, output writing, and a parallel crash phase."""
    writer = Mock()
    monkeypatch.setattr(
        session.config.pluginmanager,
        'hasplugin',
        lambda name: name == 'terminalreporter',
    )
    monkeypatch.setattr(session.config, 'get_terminal_writer', lambda: writer)
    reports = [report_data('setup'), report_data('call'), report_data('teardown')]
    for report in reports:
        report['$report_type'] = 'TestReport'
    response = {
        'exitcode': 0,
        'finished': ['test.py::test_a'],
        'assigned': ['test.py::test_a'],
        'reports': reports,
        'output': 'worker output',
        'warnings': [
            {
                'category': 'UserWarning',
                'message': 'warn',
                'filename': 'f.py',
                'lineno': 1,
                'nodeid': 'test.py::test_a',
            }
        ],
    }
    replay(session, response, ['test.py::test_a'])
    writer.write.assert_called_once_with('worker output')

    crash = [xdist_report('a', 'setup'), xdist_report('a', '???', outcome='failed')]
    replay(
        session,
        {'exitcode': 1, 'finished': ['a'], 'reports': crash},
        ['a'],
        parallel=True,
    )


def test_replay_converts_longrepr_lists(session: pytest.Session) -> None:
    """Convert JSON lists in longrepr back into the tuple pytest expects."""
    reports = [report_data('setup'), report_data('call'), report_data('teardown')]
    for report in reports:
        report['$report_type'] = 'TestReport'
    reports[0]['longrepr'] = ['a', 1, 'b']
    replay(
        session,
        {
            'exitcode': 0,
            'finished': ['test.py::test_a'],
            'assigned': ['test.py::test_a'],
            'reports': reports,
        },
        ['test.py::test_a'],
    )


@pytest.mark.parametrize('assigned', [None, 'not a list', [42]])
def test_unchecked_reports_still_require_valid_assignment(
    session: pytest.Session, assigned: object
) -> None:
    """Validate worker-assigned identifiers even when controller fingerprints are disabled."""
    with pytest.raises(WorkerError, match='malformed assigned tests'):
        replay(session, {'assigned': assigned}, None)


def xdist_report(
    nodeid: str, when: str, worker: str = 'gw0', outcome: str = 'passed'
) -> Dict[str, object]:
    return {
        'nodeid': nodeid,
        'when': when,
        'worker_id': worker,
        'outcome': outcome,
        'location': ('test.py', 0, 'test'),
        'keywords': {},
        'longrepr': None,
        '$report_type': 'TestReport',
    }


def test_parallel_reports_accept_interleaving_and_completion_order(
    session: pytest.Session,
) -> None:
    """Accept interleaved reports and completion order independent of assignment order.

    Synthetic reports make gw1 finish its test between gw0's setup and call,
    exercising per-worker phase tracking without depending on process timing.
    """
    reports = [
        xdist_report('a', 'setup'),
        xdist_report('b', 'setup', 'gw1'),
        xdist_report('b', 'call', 'gw1'),
        xdist_report('b', 'teardown', 'gw1'),
        xdist_report('a', 'call'),
        xdist_report('a', 'teardown'),
    ]
    replay(
        session,
        {'exitcode': 0, 'finished': ['b', 'a'], 'reports': reports},
        ['a', 'b'],
        parallel=True,
    )
    assert session.testsfailed == 0


@pytest.mark.parametrize('finished', [[], ['a', 'a'], ['a', 'unexpected']])
def test_parallel_finished_tests_cannot_omit_or_duplicate_assignments(
    session: pytest.Session, finished: List[str]
) -> None:
    """Reject successful parallel results with missing, repeated, or unassigned completions."""
    with pytest.raises(WorkerError, match='exactly once'):
        replay(
            session,
            {'exitcode': 0, 'finished': finished, 'reports': []},
            ['a', 'b'],
            parallel=True,
        )


@pytest.mark.parametrize('parallel', [False, True])
def test_finished_tests_must_be_strings(
    session: pytest.Session, parallel: bool
) -> None:
    """Require string completion identifiers in both serial and parallel results."""
    with pytest.raises(WorkerError, match='malformed finished'):
        replay(
            session,
            {'exitcode': 0, 'finished': [{}], 'reports': []},
            ['a'],
            parallel=parallel,
        )


def test_parallel_failfast_can_finish_a_nonprefix_subset(
    session: pytest.Session,
) -> None:
    """Allow parallel failfast to finish a later assignment before earlier tests run.

    Only the second assigned test reports a failure, demonstrating why a valid
    parallel failfast result need not be a prefix of the assignment list.
    """
    session.config.option.maxfail = 1
    reports = [
        xdist_report('b', 'setup'),
        xdist_report('b', 'call', outcome='failed'),
        xdist_report('b', 'teardown'),
    ]
    replay(
        session,
        {'exitcode': 1, 'finished': ['b'], 'reports': reports},
        ['a', 'b'],
        parallel=True,
    )
    assert session.testsfailed == 1


@pytest.mark.parametrize(
    ('reports', 'finished', 'message'),
    [
        ([xdist_report('a', 'setup')], ['a'], 'incomplete set'),
        ([dict(xdist_report('a', 'teardown'), worker_id=None)], ['a'], 'worker ID'),
        (
            [xdist_report('b', 'setup'), xdist_report('a', 'teardown')],
            ['a'],
            'incomplete test phases',
        ),
        (
            [xdist_report('a', 'setup'), xdist_report('a', 'teardown')],
            ['a'],
            'incomplete test phases',
        ),
        (
            [
                xdist_report('a', 'setup', 'gw1'),
                xdist_report('a', '???', outcome='failed'),
            ],
            ['a'],
            'unterminated',
        ),
        ([xdist_report('a', '???')], ['a'], 'malformed crash phases'),
        (
            [xdist_report('a', 'call'), xdist_report('a', '???', outcome='failed')],
            ['a'],
            'malformed crash phases',
        ),
        (
            [xdist_report('a', 'teardown'), xdist_report('a', 'teardown')],
            ['a'],
            'incomplete set',
        ),
    ],
)
def test_invalid_parallel_phases_fail(
    session: pytest.Session,
    reports: List[Dict[str, object]],
    finished: List[str],
    message: str,
) -> None:
    """Reject inconsistent parallel report phases even when failfast permits partial results.

    Handcrafted report streams exercise invalid worker IDs, phase sequences,
    and xdist's '???' crash phase without relying on nondeterministic crashes.
    """
    session.config.option.maxfail = 1
    with pytest.raises(WorkerError, match=message):
        replay(
            session,
            {'exitcode': 1, 'finished': finished, 'reports': reports},
            ['a', 'b'],
            parallel=True,
        )


class FakePool:
    def __init__(
        self,
        record: Dict[str, object],
        session: pytest.Session,
        fail_after: int = -1,
        stop_after: int = -1,
        cleanup_error: Optional[Exception] = None,
    ) -> None:
        self.record = record
        self.session = session
        self.fail_after = fail_after
        self.stop_after = stop_after
        self.cleanup_error = cleanup_error

    def __enter__(self) -> 'FakePool':
        return self

    def __exit__(
        self, exc_type: object, exc_value: object, traceback: object
    ) -> Literal[False]:
        self.record['exit'] = (exc_type, exc_value)
        if self.cleanup_error is not None:
            raise self.cleanup_error
        return False

    def run_many(self, jobs: List[List[str]]):
        batches = cast(List[List[List[str]]], self.record.setdefault('batches', []))
        batches.append(jobs)
        self.record['jobs'] = [job for batch in batches for job in batch]
        self.record['path_at_run'] = os.environ.get('PATH')
        for index, job in enumerate(jobs):
            request = Request.unpack(shlex.split(job[0])[-1])
            nodeid = self.record['nodeids'][index]  # type: ignore[index]
            data = {
                'version': 1,
                'exitcode': 0,
                'finished': [nodeid],
                'assigned': [nodeid],
                'reports': [],
            }
            yield [SimpleRunResult(True, 0, request.marker + encode(data), '')]
            if index == self.fail_after:
                self.session.shouldfail = 'limit'
            if index == self.stop_after:
                self.session.shouldstop = 'stop'


class FakeManager:
    def __init__(
        self,
        record: Dict[str, object],
        session: pytest.Session,
        fail_after: int = -1,
        stop_after: int = -1,
        cleanup_error: Optional[Exception] = None,
    ) -> None:
        self.record = record
        self.session = session
        self.fail_after = fail_after
        self.stop_after = stop_after
        self.cleanup_error = cleanup_error
        self.path = Path()

    def pool(self, **kwargs: object) -> FakePool:
        self.record['pool'] = kwargs
        return FakePool(
            self.record,
            self.session,
            self.fail_after,
            self.stop_after,
            self.cleanup_error,
        )


def run_session(  # noqa: PLR0913
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    record: Dict[str, object],
    fail_after: int = -1,
    stop_after: int = -1,
    check_fingerprints: bool = False,
    isolates: int = 2,
    tests_per_shard: int = 1,
    python: str = '',
    cleanup_error: Optional[Exception] = None,
    invocation: Optional[Path] = None,
    nested_dist: Optional[str] = None,
) -> None:
    config = pytester.parseconfigure()
    config.invocation_params = SimpleNamespace(dir=invocation or pytester.path)  # type: ignore[attr-defined, assignment]
    if nested_dist is not None:
        config.stash[NESTED] = True
        config.stash[NESTED_DIST] = nested_dist
    session = pytest.Session.from_config(config)
    nodeids = [f'test.py::test_{index}' for index in range(3)]
    session.items = [
        cast(pytest.Item, SimpleNamespace(nodeid=nodeid)) for nodeid in nodeids
    ]
    config.stash[ARGUMENTS] = []
    record['nodeids'] = nodeids
    manager = FakeManager(record, session, fail_after, stop_after, cleanup_error)

    def factory(
        path: Path, exclude: List[str], prepare: List[str], packages: List[str]
    ) -> Dict[str, FakeManager]:
        record['throng'] = (path, exclude, prepare, packages)
        return {'probe': manager}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr('throngtest.runner.replay', lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = isolates
    settings.tests_per_shard = tests_per_shard
    settings.backend = 'probe'
    settings.check_fingerprints = check_fingerprints
    if python:
        settings.python = python
    Runner(settings).pytest_runtestloop(session)


def test_runner_dispatches_every_shard_through_pool(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Use run_many with one task per logical shard and no controller thread pool."""
    record: Dict[str, object] = {}
    run_session(pytester, monkeypatch, record)
    jobs = cast(List[List[str]], record['jobs'])
    assert len(jobs) == 3
    assert all(len(job) == 1 for job in jobs)
    assert [len(batch) for batch in cast(List[List[List[str]]], record['batches'])] == [
        2,
        1,
    ]
    assert record['pool'] == {
        'size': 2,
        'reuse': True,
        'infrastructure_retries': 1,
        'exit_fast_if_exception': True,
        'indicate_fast_exit': False,
    }
    throng_call = cast(tuple, record['throng'])
    assert throng_call[0] == pytester.path
    assert throng_call[1] == Settings(_sources=[]).exclude
    assert throng_call[2] is None
    assert throng_call[3] == ['pytest', 'throngtest']
    assert record['exit'][0] is None  # type: ignore[index]


def test_runner_handles_invocation_outside_root(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Use the project root when the invocation directory is outside it."""
    record: Dict[str, object] = {}
    run_session(
        pytester,
        monkeypatch,
        record,
        isolates=1,
        tests_per_shard=10,
        invocation=tmp_path,
    )
    assert len(cast(List[List[str]], record['jobs'])) == 1


def test_runner_allows_unique_nodeids_with_nested_scheduler(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dispatch unique node IDs even when a collapsing nested scheduler is active."""
    record: Dict[str, object] = {}
    run_session(pytester, monkeypatch, record, nested_dist='loadfile')
    assert len(cast(List[List[str]], record['jobs'])) == 3


def test_runner_uses_auto_shard_count_without_a_per_shard_target(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve one logical shard per isolate when tests_per_shard is zero."""
    record: Dict[str, object] = {}
    run_session(pytester, monkeypatch, record, isolates=2, tests_per_shard=0)
    assert len(cast(List[List[str]], record['jobs'])) == 2


def test_runner_limits_pool_size_to_shard_count(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not create idle pool workers beyond the number of shards."""
    record: Dict[str, object] = {}
    run_session(pytester, monkeypatch, record, isolates=4, tests_per_shard=2)
    assert record['pool']['size'] == 2  # type: ignore[index]
    assert len(cast(List[List[str]], record['jobs'])) == 2


def test_runner_applies_python_environment_to_pool_tasks(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Expose the configured interpreter's scripts directory to pool commands."""
    scripts = tmp_path / 'venv' / 'bin'
    scripts.mkdir(parents=True)
    executable = scripts / 'python'
    executable.touch()
    monkeypatch.setenv('PATH', '/elsewhere')
    record: Dict[str, object] = {}
    run_session(
        pytester,
        monkeypatch,
        record,
        isolates=1,
        tests_per_shard=10,
        python=str(executable),
    )
    assert cast(str, record['path_at_run']).split(os.pathsep)[0] == str(scripts)
    assert os.environ['PATH'] == '/elsewhere'


def test_runner_raises_failfast_inside_pool_context(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Let an exception leave the pool context so throng can cancel queued work."""
    record: Dict[str, object] = {}
    with pytest.raises(pytest.Session.Failed, match='limit'):
        run_session(pytester, monkeypatch, record, fail_after=0)
    assert record['exit'][0] is pytest.Session.Failed  # type: ignore[index]


def test_runner_preserves_failfast_when_pool_cleanup_fails(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep the controller's stop exception instead of an INTERNALERROR."""
    record: Dict[str, object] = {}
    with pytest.raises(pytest.Session.Failed, match='limit'):
        run_session(
            pytester,
            monkeypatch,
            record,
            fail_after=0,
            cleanup_error=RuntimeError('cleanup failed'),
        )


def test_control_exception_finds_nested_control_error(
    pytester: pytest.Pytester,
) -> None:
    """Walk through unrelated cleanup wrappers to the original control error."""
    session = pytest.Session.from_config(pytester.parseconfigure())
    original = WorkerError('original')
    middle = RuntimeError('middle')
    middle.__context__ = original
    outer = RuntimeError('outer')
    outer.__context__ = middle
    assert control_exception(outer, session) is original


def test_runner_preserves_worker_error_when_cleanup_fails(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report the original protocol error when cleanup fails afterwards."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    class ErrorPool(FakePool):
        def __init__(self, record: Dict[str, object], session: pytest.Session) -> None:
            super().__init__(
                record, session, cleanup_error=RuntimeError('cleanup failed')
            )

        def run_many(self, jobs: List[List[str]]):
            self.record['jobs'] = jobs
            yield from ()
            raise WorkerError('protocol failed')

    class ErrorManager(FakeManager):
        def pool(self, **kwargs: object) -> FakePool:
            self.record['pool'] = kwargs
            return ErrorPool(self.record, self.session)

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': ErrorManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    assert 'protocol failed' in str(caught.value)
    assert 'cleanup failed' not in str(caught.value)


def test_runner_reports_cleanup_failure_on_success(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Turn a pool cleanup failure without another error into a backend failure."""
    record: Dict[str, object] = {}
    with pytest.raises(pytest.exit.Exception) as caught:
        run_session(
            pytester, monkeypatch, record, cleanup_error=RuntimeError('cleanup failed')
        )
    message = str(caught.value)
    assert 'releasing pool failed' in message
    assert 'cleanup failed' in message
    assert 'technical: RuntimeError' in message
    assert caught.value.returncode == 3


def test_runner_raises_shouldstop_inside_pool_context(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Treat a controller stop as an exception so queued work is cancelled."""
    record: Dict[str, object] = {}
    with pytest.raises(pytest.Session.Interrupted, match='stop'):
        run_session(pytester, monkeypatch, record, stop_after=0)
    assert record['exit'][0] is pytest.Session.Interrupted  # type: ignore[index]


def test_runner_propagates_pool_usage_errors(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not wrap a configuration error raised while creating the pool."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    class UsageManager(FakeManager):
        def pool(self, **_kwargs: object) -> FakePool:
            raise pytest.UsageError('bad pool')

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': UsageManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.UsageError, match='bad pool'):
        Runner(settings).pytest_runtestloop(session)


def test_runner_reports_registry_build_failures(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A broken plugin registry names its own stage, not pool release."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    def factory(*_args: object, **_kwargs: object) -> Dict[str, FakeManager]:
        raise ValueError('Mutacomp settings are broken')

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    message = str(caught.value)
    assert 'pool (backend=probe): building the backend registry failed' in message
    assert 'Mutacomp settings are broken' in message
    assert 'releasing pool' not in message


def test_runner_propagates_registry_usage_errors(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not wrap a configuration error raised while building the registry."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    def factory(*_args: object, **_kwargs: object) -> Dict[str, FakeManager]:
        raise pytest.UsageError('unknown backend plugin')

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.UsageError, match='unknown backend plugin'):
        Runner(settings).pytest_runtestloop(session)


def test_runner_propagates_session_failures_from_registry(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session-failure signal from the registry propagates instead of being wrapped."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    def factory(*_args: object, **_kwargs: object) -> Dict[str, FakeManager]:
        raise session.Failed('maxfail reached')

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.Session.Failed, match='maxfail reached'):
        Runner(settings).pytest_runtestloop(session)


@pytest.mark.parametrize(
    ('error', 'message'),
    [
        (RuntimeError('task failed'), 'task failed\n\ntechnical: RuntimeError'),
        (WorkerError('task failed'), 'task failed'),
    ],
)
def test_runner_wraps_task_errors_with_shard_number(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    message: str,
) -> None:
    """Keep task failures inside the shard context and convert them to pytest.exit."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    class ErrorPool(FakePool):
        def run_many(self, jobs: List[List[str]]):
            self.record['jobs'] = jobs
            yield from ()
            raise error

    class ErrorManager(FakeManager):
        def pool(self, **kwargs: object) -> FakePool:
            self.record['pool'] = kwargs
            return ErrorPool(self.record, self.session)

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': ErrorManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    assert message in str(caught.value)


def test_runner_prefixes_worker_response_errors_with_shard(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Include the failing shard and backend in worker protocol errors."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': FakeManager({'nodeids': ['test.py::test_a']}, session)}

    def broken_result(*_args: object, **_kwargs: object) -> Dict[str, object]:
        raise WorkerError('worker terminated without a result')

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    monkeypatch.setattr('throngtest.runner.interpret_result', broken_result)
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    assert 'shard 1 (backend=probe): worker terminated without a result' in str(
        caught.value
    )


def test_pool_is_created_after_environment_sanitization(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Read the pool snapshot only after coverage and PATH adjustments."""
    scripts = tmp_path / 'venv' / 'bin'
    scripts.mkdir(parents=True)
    executable = scripts / 'python'
    executable.touch()
    monkeypatch.setenv('PATH', '/elsewhere')
    monkeypatch.setenv('COVERAGE_PROCESS_START', '/controller/pyproject.toml')
    monkeypatch.setenv('COV_CORE_SOURCE', 'controller')
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []
    record: Dict[str, object] = {}

    class RecordingManager(FakeManager):
        def pool(self, **_kwargs: object) -> FakePool:
            record.update(
                coverage=os.environ.get('COVERAGE_PROCESS_START'),
                cov_source=os.environ.get('COV_CORE_SOURCE'),
                path=os.environ.get('PATH'),
            )
            raise pytest.UsageError('recorded')

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': RecordingManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: (['agent'], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    settings.python = str(executable)
    with pytest.raises(pytest.UsageError, match='recorded'):
        Runner(settings).pytest_runtestloop(session)
    assert record['coverage'] is None
    assert record['cov_source'] is None
    assert cast(str, record['path']).split(os.pathsep)[0] == str(scripts)
    assert os.environ['COVERAGE_PROCESS_START'] == '/controller/pyproject.toml'
    assert os.environ['COV_CORE_SOURCE'] == 'controller'
    assert os.environ['PATH'] == '/elsewhere'


def test_runner_wraps_replay_exceptions_with_shard_number(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Attach the failing shard number to unexpected replay errors."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': FakeManager({'nodeids': ['test.py::test_a']}, session)}

    def broken_replay(*_args: object, **_kwargs: object) -> None:
        raise ValueError('replay failed')

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    monkeypatch.setattr('throngtest.runner.replay', broken_replay)
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    assert 'shard 1: replay failed' in str(caught.value)


def test_runner_propagates_pytest_failure_from_replay(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not convert pytest's own outcome exceptions into backend errors."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': FakeManager({'nodeids': ['test.py::test_a']}, session)}

    def failing_replay(*_args: object, **_kwargs: object) -> None:
        raise pytest.fail.Exception('stop from hook')

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    monkeypatch.setattr('throngtest.runner.replay', failing_replay)
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.fail.Exception, match='stop from hook'):
        Runner(settings).pytest_runtestloop(session)


def test_runner_reports_interrupted_worker(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After replaying an interrupted worker, preserve pytest's exit code 2."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    class InterruptedPool(FakePool):
        def run_many(self, jobs: List[List[str]]):
            self.record['jobs'] = jobs
            for job in jobs:
                request = Request.unpack(shlex.split(job[0])[-1])
                yield [
                    SimpleRunResult(
                        True,
                        2,
                        request.marker
                        + encode(
                            {
                                'version': 1,
                                'exitcode': 2,
                                'finished': [],
                                'assigned': [],
                                'reports': [],
                            }
                        ),
                        '',
                    )
                ]

    class InterruptedManager(FakeManager):
        def pool(self, **kwargs: object) -> FakePool:
            self.record['pool'] = kwargs
            return InterruptedPool(self.record, self.session)

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': InterruptedManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    assert caught.value.returncode == 2


def test_runner_reports_worker_exit_five_with_nested_errors(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Preserve exit code 5 and nested xdist diagnostics from an empty shard."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    class EmptyPool(FakePool):
        def run_many(self, jobs: List[List[str]]):
            self.record['jobs'] = jobs
            for job in jobs:
                request = Request.unpack(shlex.split(job[0])[-1])
                response = {
                    'version': 1,
                    'exitcode': 5,
                    'finished': [],
                    'assigned': [],
                    'reports': [],
                    'nested_errors': ['node failed'],
                }
                yield [SimpleRunResult(True, 5, request.marker + encode(response), '')]

    class EmptyManager(FakeManager):
        def pool(self, **kwargs: object) -> FakePool:
            self.record['pool'] = kwargs
            return EmptyPool(self.record, self.session)

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': EmptyManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    settings.check_fingerprints = True
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    assert caught.value.returncode == 5
    assert 'worker exited with code 5: node failed' in str(caught.value)


def test_runner_keeps_no_tests_exit_code_when_no_shard_reports(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Leave the collected count unchanged only when no shard finished tests."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    class EmptyPool(FakePool):
        def run_many(self, jobs: List[List[str]]):
            self.record['jobs'] = jobs
            return iter(())

    class EmptyManager(FakeManager):
        def pool(self, **kwargs: object) -> FakePool:
            self.record['pool'] = kwargs
            return EmptyPool(self.record, self.session)

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': EmptyManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    Runner(settings).pytest_runtestloop(session)
    assert session.testscollected == 0


def test_runner_wraps_pool_errors_and_exits(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report a backend failure with its shard number through pytest.exit."""
    config = pytester.parseconfigure()
    session = pytest.Session.from_config(config)
    session.items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::test_a'))]
    config.stash[ARGUMENTS] = []

    class BrokenManager(FakeManager):
        def pool(self, **_kwargs: object) -> FakePool:
            raise NotSuccessfulRunError(
                'backend failed', SimpleRunResult(False, 7, 'out', 'err')
            )

    def factory(
        path: Path,  # noqa: ARG001
        exclude: List[str],  # noqa: ARG001
        prepare: List[str],  # noqa: ARG001
        packages: List[str],  # noqa: ARG001
    ) -> Dict[str, FakeManager]:
        return {'probe': BrokenManager({}, session)}

    monkeypatch.setattr('throngtest.runner.throng', factory)
    monkeypatch.setattr(
        'throngtest.runner.coverage_plan', lambda *_args: ([], None, None)
    )
    settings = Settings(_sources=[])
    settings.isolates = 1
    settings.backend = 'probe'
    with pytest.raises(pytest.exit.Exception) as caught:
        Runner(settings).pytest_runtestloop(session)
    assert 'shard 1 (backend=probe)' in str(caught.value)
    assert 'command exit code: 7' in str(caught.value)
    assert caught.value.returncode == 3
