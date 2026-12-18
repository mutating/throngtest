"""Coordinate test shards through throng's isolate pool."""

import os
import shlex
import sys
import warnings
from collections import Counter
from contextlib import ExitStack, contextmanager
from pathlib import Path
from typing import Dict, Iterator, List, Optional, Sequence, Set, Tuple, Union, cast
from uuid import uuid4

import pytest
from cantok import AbstractToken, DefaultToken
from throng import AbstractIsolate, AbstractManager, throng
from throng.abstracts.results import RunResultProtocol
from throng.errors import (
    CannotInstallDependencyError,
    InterruptedInstallationError,
    NotSuccessfulRunError,
    PreparationCommandFailedError,
)

from throngtest.coverage import coverage_agents
from throngtest.coverage_transport import receive
from throngtest.distribution import (
    collection_difference,
    fingerprint,
    partition,
    shard_count,
)
from throngtest.protocol import (
    Request,
    WorkerError,
    insert_before_separator,
    read_response,
)
from throngtest.settings import ARGUMENTS, Settings
from throngtest.xdist import NESTED, NESTED_DIST

VALUE_OPTIONS = frozenset(
    (
        '--isolates',
        '--tests-per-shard',
        '--backend',
        '--distribution',
        '--python',
        '--exclude',
        '--preparation',
        '--packages',
        '-k',
        '--keyword',
        '-m',
        '--marker',
        '-c',
        '--config-file',
        '-o',
        '--override-ini',
        '-p',
        '--plugin',
        '-W',
        '--pythonwarnings',
        '-n',
        '--numprocesses',
        '--dist',
        '--tx',
        '--px',
        '--max-worker-restart',
        '--basetemp',
        '--junitxml',
        '--junit-prefix',
        '--ignore',
        '--ignore-glob',
        '--deselect',
        '--confcutdir',
        '--maxfail',
        '--tb',
        '--capture',
        '--import-mode',
        '--color',
        '--code-highlight',
        '--log-level',
        '--log-format',
        '--log-date-format',
        '--log-file',
        '--log-file-level',
        '--log-file-format',
        '--log-file-date-format',
        '--cov',
        '--cov-report',
        '--cov-config',
        '--cov-fail-under',
        '--cov-context',
        '--rsyncdir',
    )
)
CONTROLLER_OPTIONS = frozenset(('--tests-per-shard',))
OPTIONAL_VALUE_OPTIONS = frozenset(('--cov',))
PATH_VALUE_OPTIONS = frozenset(
    (
        '--ignore',
        '--ignore-glob',
        '--confcutdir',
        '--cov',
        '--cov-config',
        '-c',
        '--config-file',
    )
)


def relocate(argument: str, root: Path, invocation: Path, directory: Path) -> str:
    """Relocate project paths without interpreting pytest's other arguments."""
    if (
        not argument
        or argument.partition('=')[0] in VALUE_OPTIONS
        or (argument.startswith('-') and '=' not in argument)
    ):
        return argument
    prefix, separator, value = (
        argument.partition('=') if argument.startswith('-') else ('', '', argument)
    )
    path, *selectors = value.split('::')
    candidate = Path(path)
    if not candidate.is_absolute():
        if invocation == directory:
            return argument
        candidate = invocation / candidate
    candidate = Path(os.path.normpath(str(candidate)))
    if candidate.exists():
        try:
            candidate.relative_to(root)
        except ValueError:
            return argument
        value = '::'.join([os.path.relpath(candidate, directory), *selectors])
    return prefix + separator + value


def coverage_plan(
    config: pytest.Config, backend: str, root: Optional[Path] = None
) -> Tuple[List[str], Optional[Dict[str, str]], Optional[Dict[str, Dict[str, object]]]]:
    """Select every active coverage agent and its controller-side data file."""
    agents = coverage_agents()
    enabled = [name for name, agent in agents.items() if agent.active(config)]
    if shared_local_coverage(backend):
        # coverage.py already starts in each local child and writes to the
        # explicit controller path. Other active agents still participate.
        enabled = [name for name in enabled if name != 'python_coverage']
    if not enabled:
        return [], None, None
    return (
        enabled,
        {name: str(Path(agents[name].data_file()).absolute()) for name in enabled},
        {name: agents[name].configuration(root or config.rootpath) for name in enabled},
    )


def shared_local_coverage(backend: str) -> bool:
    """Detect a local, parallel coverage.py run writing to a shared data path."""
    data_file = os.environ.get('COVERAGE_FILE')
    if (
        backend != 'local'
        or not os.environ.get('COVERAGE_PROCESS_START')
        or not data_file
        or not Path(data_file).is_absolute()
    ):
        return False
    try:
        from coverage import Coverage  # noqa: PLC0415
    except ImportError:
        return False
    current = Coverage.current()
    return current is not None and bool(current.config.parallel)


def coverage_environment_needed(shared: bool, enabled: Sequence[str]) -> bool:
    """Keep process-startup coverage only when no collector conflicts with it."""
    return bool(enabled) and not (shared and 'pytest_cov' not in enabled)


@contextmanager
def isolate_coverage_environment(enabled: bool) -> Iterator[None]:
    """Keep controller-only coverage paths out of potentially remote Python."""
    names = (
        'COVERAGE_PROCESS_START',
        'COV_CORE_SOURCE',
        'COV_CORE_CONFIG',
        'COV_CORE_DATAFILE',
        'COV_CORE_BRANCH',
        'COV_CORE_CONTEXT',
    )
    saved = {
        name: os.environ.pop(name) for name in names if enabled and name in os.environ
    }
    try:
        yield
    finally:
        os.environ.update(saved)


@contextmanager
def python_environment(python: str) -> Iterator[None]:
    """Make the configured interpreter's scripts directory discoverable.

    Throng's built-in installers execute a bare ``pip`` command. When pytest is
    launched as ``venv/bin/python -m pytest`` without activating the venv,
    PATH still points at another interpreter. Prefer the pip installed next to
    the configured absolute Python path so installs target the same runtime.
    """
    executable = Path(python)
    if not executable.is_absolute() or not executable.parent.is_dir():
        yield
        return
    saved = os.environ.get('PATH')
    os.environ['PATH'] = str(executable.parent) + (os.pathsep + saved if saved else '')
    try:
        yield
    finally:
        if saved is None:
            os.environ.pop('PATH', None)
        else:
            os.environ['PATH'] = saved


def worker_arguments(
    config: pytest.Config,
    root: Path,
    invocation: Path,
    directory: Path,
    snapshot_root: Optional[Path] = None,
) -> List[str]:
    """Preserve effective pytest options while relocating project paths."""
    base = snapshot_root or root
    arguments: List[str] = []
    preserve_value = False
    preserve_option = ''
    skip_value = False
    positional = False
    for argument in config.stash[ARGUMENTS]:
        if skip_value:
            skip_value = False
            continue
        if positional:
            arguments.append(relocate(argument, base, invocation, base / directory))
            continue
        if preserve_value:
            if preserve_option not in OPTIONAL_VALUE_OPTIONS or not (
                argument == '--' or argument.startswith('-')
            ):
                if preserve_option in PATH_VALUE_OPTIONS:
                    arguments.append(
                        relocate_path_value(
                            preserve_option,
                            argument,
                            base,
                            invocation,
                            base / directory,
                        )
                    )
                else:
                    arguments.append(argument)
                preserve_value = False
                continue
            preserve_value = False
        if argument == '--':
            arguments.append(argument)
            positional = True
            continue
        if argument in CONTROLLER_OPTIONS:
            arguments.extend(('-o', 'addopts='))
            skip_value = True
            continue
        if any(argument.startswith(option + '=') for option in CONTROLLER_OPTIONS):
            arguments.extend(('-o', 'addopts='))
            continue
        path_option = next(
            (
                option
                for option in PATH_VALUE_OPTIONS
                if argument.startswith(option + '=')
            ),
            None,
        )
        relocated_argument = argument
        if path_option is not None:
            relocated_argument = (
                path_option
                + '='
                + relocate_path_value(
                    path_option,
                    argument[len(path_option) + 1 :],
                    base,
                    invocation,
                    base / directory,
                )
            )
        elif argument.startswith('-c') and argument != '-c':
            relocated_argument = '-c' + relocate_path_value(
                '-c', argument[2:], base, invocation, base / directory
            )
        arguments.append(
            relocate(relocated_argument, base, invocation, base / directory)
        )
        preserve_value = argument in VALUE_OPTIONS
        preserve_option = argument
    return insert_before_separator(
        arguments, ['--rootdir', os.path.relpath(root, base / directory)]
    )


def relocate_path_value(
    option: str, value: str, root: Path, invocation: Path, directory: Path
) -> str:
    """Relocate path-valued options, including absolute glob patterns."""
    if option != '--ignore-glob':
        candidate = Path(value) if Path(value).is_absolute() else (invocation / value)
        candidate = Path(os.path.normpath(str(candidate)))
        try:
            relative = candidate.relative_to(root)
        except ValueError:
            if not Path(value).is_absolute():
                return os.path.join(os.path.relpath(invocation, directory), value)
            return value
        return str(Path(os.path.relpath(root / relative, directory)))
    root_text = str(root)
    pattern_path = (
        Path(value) if Path(value).is_absolute() else (invocation / value).resolve()
    )
    pattern = str(pattern_path)
    if pattern != root_text and not pattern.startswith(root_text + os.sep):
        return value
    relative_root = os.path.relpath(root, directory)
    suffix = pattern[len(root_text) :].lstrip(os.sep)
    return os.path.join(relative_root, suffix) if suffix else relative_root


def build_requests(  # noqa: PLR0913
    arguments: List[str],
    fingerprint: Optional[str],
    shards: int,
    distribution: str,
    directory: Path,
    coverage_agents: Optional[List[str]],
    coverage_targets: Optional[Dict[str, str]],
    coverage_configurations: Optional[Dict[str, Dict[str, object]]],
) -> List[Request]:
    """Build one wire request per logical test shard."""
    return [
        Request(
            arguments=arguments,
            fingerprint=fingerprint,
            isolates=shards,
            distribution=distribution,
            shard=index,
            marker=f'THRONGTEST_{uuid4().hex}:',
            directory=str(directory),
            coverage_agents=coverage_agents,
            coverage_targets=coverage_targets,
            coverage_configurations=coverage_configurations,
        )
        for index in range(shards)
    ]


def worker_command(python: str, request: Request) -> str:
    return shlex.join(
        [
            python,
            '-c',
            'from throngtest.worker import main; import sys; main(sys.argv[1])',
            request.pack(),
        ]
    )


def coverage_command(python: str, request: Request) -> str:
    return shlex.join(
        [
            python,
            '-c',
            'from throngtest.coverage_transport import export; import sys; export(sys.argv[1])',
            request.pack(),
        ]
    )


def build_jobs(
    requests: Sequence[Request], python: str, coverage: bool
) -> List[List[str]]:
    """Build pool tasks; every task stays on one isolate, including coverage export."""
    jobs: List[List[str]] = []
    for request in requests:
        job = [worker_command(python, request)]
        if coverage:
            job.append(coverage_command(python, request))
        jobs.append(job)
    return jobs


BASE_PACKAGES = ['pytest', 'throngtest']
MAX_DETAIL_LINES = 40
NO_ERROR_MESSAGE = '(no error message)'
PREPARATION_STAGE_ATTRIBUTE = '_throngtest_isolate_preparation'
ACQUISITION_PHASE = 'acquisition'
COMMANDS_PHASE = 'commands'
INSTALLING_ACTIVITY = 'installing packages'


def mark_preparation_stage(
    error: BaseException, phase: str = ACQUISITION_PHASE
) -> None:
    """Tag an error with the preparation sub-phase it happened in."""
    setattr(error, PREPARATION_STAGE_ATTRIBUTE, phase)


def cause_chain(error: BaseException) -> Iterator[BaseException]:
    """Yield an exception and its causes, tolerating accidental cycles."""
    seen: Set[int] = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__


def preparation_activity(error: BaseException) -> Optional[str]:
    """Name the failing preparation sub-stage, or None when not a preparation error.

    Installation and preparation-command failures carry their own throng error
    types; the preparation tag places every other error in the sub-phase that
    was already running when it escaped.
    """
    phase = cast(Optional[str], getattr(error, PREPARATION_STAGE_ATTRIBUTE, None))
    for cause in cause_chain(error):
        if isinstance(
            cause, (InterruptedInstallationError, CannotInstallDependencyError)
        ):
            return INSTALLING_ACTIVITY
        if isinstance(cause, PreparationCommandFailedError):
            return 'running preparation commands'
    if phase == COMMANDS_PHASE:
        return 'running preparation commands'
    if phase == ACQUISITION_PHASE:
        return 'provisioning the isolate'
    return None


def result_carrier(
    error: BaseException,
) -> Optional[Union[NotSuccessfulRunError, CannotInstallDependencyError]]:
    """Find the first exception in the cause chain carrying a command result."""
    for cause in cause_chain(error):
        if (
            isinstance(cause, (NotSuccessfulRunError, CannotInstallDependencyError))
            and cause.result is not None
        ):
            return cause
    return None


def deepest_message(error: BaseException) -> str:
    """Use the deepest non-empty cause message; it is the most specific one."""
    message = str(error)
    for cause in cause_chain(error):
        if str(cause).strip():
            message = str(cause)
    return message


def specific_messages(error: BaseException) -> List[str]:
    """Render what was attempted and the root cause wrapped below it.

    The first exception carrying a command result names the concrete action.
    A loss or backend failure wrapped below explains it further; when its
    message differs, both appear instead of the deepest message alone.
    """
    carrier = result_carrier(error)
    attempt = str(carrier).strip() if carrier is not None else ''
    root = deepest_message(error).strip()
    if not attempt:
        return [root] if root else [NO_ERROR_MESSAGE]
    if root and root != attempt:
        return [attempt, root]
    return [attempt]


def detail_lines(text: Optional[str]) -> List[str]:
    """Keep command output readable: mark empty streams and bound their size.

    Long output keeps its head and its tail because build and test failures
    usually report the diagnosis at the end of the stream.
    """
    if text is not None and not isinstance(text, str):
        # A protocol-violating backend may put anything in a stream; the
        # report must never crash while rendering somebody else's failure.
        text = repr(text)
    if not text:
        return ['(empty)']
    lines = text.splitlines()
    if len(lines) <= MAX_DETAIL_LINES:
        return lines
    half = MAX_DETAIL_LINES // 2
    hidden = len(lines) - MAX_DETAIL_LINES
    noun = 'line' if hidden == 1 else 'lines'
    return [
        *lines[:half],
        f'... ({hidden} more {noun} truncated)',
        *lines[-half:],
    ]


def result_block(error: BaseException) -> List[str]:
    """Render the command result carried by the first result-bearing exception."""
    carrier = result_carrier(error)
    if carrier is None or carrier.result is None:
        return []
    result = carrier.result
    lines = [f'command exit code: {result.returncode}']
    for label, text in (
        ('command stdout', result.stdout),
        ('command stderr', result.stderr),
    ):
        lines.append(f'{label}:')
        lines.extend(f'  {line}' for line in detail_lines(text))
    return lines


def group_members(error: BaseException) -> Sequence[BaseException]:
    """List ExceptionGroup members without importing the newer builtin type."""
    return cast(Sequence[BaseException], getattr(error, 'exceptions', ()) or ())  # type: ignore[misc]


def class_chain(error: BaseException) -> str:
    """Collect exception class names for the technical trail shown separately."""
    names: List[str] = []

    def walk(exception: BaseException) -> None:
        for cause in cause_chain(exception):
            names.append(type(cause).__name__)
        for sub in group_members(exception):
            walk(sub)

    walk(error)
    return ' -> '.join(names)


def exception_detail(error: BaseException) -> str:
    """Format causes and ExceptionGroup sub-exceptions without class names."""
    lines = specific_messages(error)
    lines.extend(result_block(error))
    for sub in group_members(error):
        lines.extend(f'  {line}' for line in exception_detail(sub).splitlines())
    return '\n'.join(lines)


def backend_error(
    error: Exception, stage: str, shard: Optional[int], settings: Settings
) -> WorkerError:
    """Keep pool phase and exception chain visible in pytest's final exit."""
    activity = preparation_activity(error)
    if activity is not None:
        summary = f'isolate preparation failed while {activity}'
    else:
        summary = f'{stage} failed'
    location = f'shard {shard + 1}' if shard is not None else 'pool'
    lines = [f'{location} (backend={settings.backend}): {summary}']
    if activity == INSTALLING_ACTIVITY:
        lines.append('')
        lines.append(
            'throngtest installs these packages in each isolate: '
            + ', '.join([*BASE_PACKAGES, *settings.packages])
        )
    lines.append('')
    lines.append(exception_detail(error))
    lines.append('')
    lines.append('technical: ' + class_chain(error))
    return WorkerError(
        '\n'.join(lines),
        exitcode=error.exitcode if isinstance(error, WorkerError) else 3,
    )


def interpret_result(
    request: Request,
    results: Sequence[RunResultProtocol],
    root: Path,
    nodeids: Sequence[str] = (),
) -> Dict[str, object]:
    """Validate one pytest command and, when present, its coverage export."""
    if not results:
        raise WorkerError('worker returned no command result')
    result = results[0]
    stdout = result.stdout or ''
    try:
        response = read_response(stdout, request.marker)
        if response.get('exitcode') != result.returncode:
            raise WorkerError('worker exit code does not match its result')
        # The decoded protocol is represented by the diagnostic below; avoid
        # flooding errors with its base64 payload. Preserve unrelated output.
        lines = stdout.splitlines(keepends=True)
        response_index = max(
            index for index, line in enumerate(lines) if line.startswith(request.marker)
        )
        stdout = ''.join(lines[:response_index])
        if stdout.endswith('\n'):
            stdout = stdout[:-1]
        stdout += ''.join(lines[response_index + 1 :])
        if response['exitcode'] not in (0, 1, 2) and not (
            response['exitcode'] == 5 and response.get('nested_errors')
        ):
            detail = str(response.get('error', ''))
            if 'collection' in response:
                collection = response['collection']
                if not isinstance(collection, list) or any(
                    not isinstance(item, str) for item in collection
                ):
                    raise WorkerError('worker returned a malformed test collection')
                detail = collection_difference(nodeids, cast(List[str], collection))
            raise WorkerError(
                f'worker exited with code {response["exitcode"]}: {detail}', exitcode=3
            )
        coverage_error: Optional[WorkerError] = None
        if request.coverage_agents and response['exitcode'] in (0, 1):
            try:
                if len(results) < 2:
                    raise WorkerError('isolate did not return coverage data')
                exported = results[1]
                if exported.returncode != 0:
                    raise WorkerError(
                        f'isolate could not export coverage: {exported.stderr or exported.stdout}'
                    )
                try:
                    coverage_payload = read_response(
                        exported.stdout or '', request.marker
                    )
                except WorkerError as error:
                    raise WorkerError(
                        f'isolate did not return coverage data: {error}\nexport stdout:\n{exported.stdout or ""}\nexport stderr:\n{exported.stderr or ""}'
                    ) from error
                receive(coverage_payload, request.coverage_targets or {}, root)
            except WorkerError as error:
                if response['exitcode'] != 1:
                    raise
                # A failing test run is more important than incomplete
                # coverage, especially with pytest-cov --maxfail/--exitfirst.
                coverage_error = error
        response['output'] = stdout + (result.stderr or '')
        if coverage_error is not None:
            response['output'] = (
                cast(str, response['output'])
                + f'\nthrongtest: coverage data was not returned: {coverage_error}'
            )
        return response
    except WorkerError as error:
        raise WorkerError(
            f'{error}\nstdout:\n{stdout}\nstderr:\n{result.stderr or ""}',
            exitcode=error.exitcode,
        ) from error


def replay_collect_reports(
    session: pytest.Session,
    response: Dict[str, object],
    seen: Dict[str, int],
    preserve_duplicates: bool = False,
) -> None:
    """Replay worker collection errors once per real occurrence."""
    reports = response.get('collect_reports')
    if isinstance(reports, list):
        entries: List[Tuple[str, Dict[str, object]]] = []
        for data in cast(List[object], reports):
            if not isinstance(data, dict):
                raise WorkerError('worker returned a malformed collection report')
            record = cast(Dict[str, object], data)
            entries.append(
                (repr((record.get('nodeid'), record.get('outcome'))), record)
            )
        counts = Counter(key for key, _data in entries)
        replayed: Dict[str, int] = Counter()
        for key, data in entries:
            baseline = seen.get(key, 0)
            if preserve_duplicates:
                if replayed[key] >= max(0, counts[key] - baseline):
                    continue
            elif key in seen:
                continue
            report = cast(
                object,
                session.config.hook.pytest_report_from_serializable(
                    config=session.config, data=data
                ),
            )
            if not isinstance(report, pytest.CollectReport):  # type: ignore[misc]
                raise WorkerError('worker returned an unexpected collection report')
            session.config.hook.pytest_collectreport(report=report)
            replayed[key] += 1
            if not preserve_duplicates:
                seen[key] = 1
        for key, count in counts.items():
            seen[key] = max(seen.get(key, 0), count)
        return
    error = response.get('error')
    worker_reports = response.get('reports')
    crash_reported = isinstance(worker_reports, list) and any(
        isinstance(item, dict) and cast(object, item.get('when')) == '???'
        for item in cast(List[object], worker_reports)
    )
    if error and not crash_reported:
        if session.config.pluginmanager.hasplugin('terminalreporter'):
            session.config.get_terminal_writer().write(str(error))
        session.testsfailed += 1


def replay_nested_errors(session: pytest.Session, response: Dict[str, object]) -> None:
    """Print xdist node failures that did not produce their own crash report."""
    errors = response.get('nested_errors')
    reports = response.get('reports')
    crash_reported = isinstance(reports, list) and any(
        isinstance(item, dict) and cast(object, item.get('when')) == '???'
        for item in cast(List[object], reports)
    )
    if crash_reported or not isinstance(errors, list):
        return
    for message in cast(List[object], errors):
        if session.config.pluginmanager.hasplugin('terminalreporter'):
            session.config.get_terminal_writer().write(str(message))
        else:
            sys.stdout.write(str(message))
            sys.stdout.flush()


def finished_tests(
    session: pytest.Session,
    response: Dict[str, object],
    expected: List[str],
    parallel: bool,
    allow_collection_error: bool = False,
) -> List[str]:
    finished = response.get('finished')
    if not isinstance(finished, list):
        raise WorkerError('worker returned malformed reports')
    if any(not isinstance(nodeid, str) for nodeid in finished):
        raise WorkerError('worker returned malformed finished tests')
    completed = cast(List[str], finished)
    matches = (
        Counter(completed) == Counter(expected) if parallel else completed == expected
    )
    if not matches:
        if (
            response['exitcode'] == 5
            and response.get('nested_errors')
            and not completed
        ):
            return completed
        if response['exitcode'] == 2:
            subset = (
                not (Counter(completed) - Counter(expected))
                if parallel
                else completed == expected[: len(completed)]
            )
            if subset:
                return completed
        if allow_collection_error and response['exitcode'] == 1 and not completed:
            return completed
        # With fail-fast pytest is allowed to finish just a prefix of a shard.
        maxfail = cast(int, session.config.getoption('maxfail'))
        subset = (
            not (Counter(completed) - Counter(expected))
            if parallel
            else completed == expected[: len(completed)]
        )
        interrupted = maxfail or (parallel and response.get('worker_crashed') is True)
        if not (interrupted and response['exitcode'] == 1 and completed and subset):
            raise WorkerError('worker did not execute its assigned tests exactly once')
    return completed


def replay(  # noqa: PLR0915
    session: pytest.Session,
    response: Dict[str, object],
    expected: Optional[List[str]],
    parallel: bool = False,
) -> None:
    if expected is None:
        assigned = response.get('assigned')
        if assigned is None and response.get('exitcode') in (2, 5):
            expected = []
        elif not isinstance(assigned, list) or any(
            not isinstance(item, str) for item in assigned
        ):
            raise WorkerError('worker returned malformed assigned tests')
        else:
            expected = cast(List[str], assigned)
    reports = response.get('reports')
    if not isinstance(reports, list):
        raise WorkerError('worker returned malformed reports')
    collection_error = bool(response.get('collect_reports') or response.get('error'))
    completed = finished_tests(session, response, expected, parallel, collection_error)
    decoded: List[pytest.TestReport] = []
    for data in cast(List[object], reports):
        if not isinstance(data, dict):
            raise WorkerError('worker returned a malformed test report')
        # JSON has no tuples; pytest's skip representation requires one.
        record = cast(Dict[str, object], data)
        longrepr = record.get('longrepr')
        if isinstance(longrepr, list):
            record['longrepr'] = tuple(cast(List[object], longrepr))
        report = cast(
            object,
            session.config.hook.pytest_report_from_serializable(
                config=session.config, data=data
            ),
        )
        if not isinstance(report, pytest.TestReport) or report.nodeid not in expected:  # type: ignore[misc]  # pytest report constructors accept arbitrary plugin attributes.
            raise WorkerError('worker returned an unexpected test report')
        decoded.append(report)
    endings = [
        report.nodeid
        for report in decoded
        if report.when == 'teardown' or (parallel and report.when == '???')
    ]
    if not (
        Counter(endings) == Counter(completed) if parallel else endings == completed
    ):
        raise WorkerError('worker returned an incomplete set of test reports')
    if parallel:
        decoded = parallel_reports(decoded)
    block: List[pytest.TestReport] = []
    for report in decoded:
        block.append(report)
        if parallel and report.when == '???' and report.failed:
            block.clear()
        elif report.when == 'teardown':
            stages = (
                ['setup', 'call', 'teardown']
                if block[0].passed
                else ['setup', 'teardown']
            )
            if [part.when for part in block] != stages or any(
                part.nodeid != report.nodeid for part in block
            ):
                raise WorkerError('worker returned incomplete test phases')
            block.clear()
    if block and response['exitcode'] != 2:
        raise WorkerError('worker returned unterminated test phases')
    if (
        response['exitcode'] == 1
        and not any(report.failed for report in decoded)
        and not session.testsfailed
        and not response.get('error')
    ):
        raise WorkerError('worker failed without reporting a test failure')
    for warning in cast(List[Dict[str, object]], response.get('warnings', [])):
        warning_message = warnings.WarningMessage(
            f'{warning["category"]}: {warning["message"]}',
            pytest.PytestWarning,
            cast(str, warning['filename']),
            cast(int, warning['lineno']),
        )
        session.config.hook.pytest_warning_recorded.call_historic(
            kwargs={
                'warning_message': warning_message,
                'when': 'runtest',
                'nodeid': warning['nodeid'],
                'location': None,
            }
        )
    for report in decoded:
        if report.when == 'setup':
            session.config.hook.pytest_runtest_logstart(
                nodeid=report.nodeid, location=report.location
            )
        session.config.hook.pytest_runtest_logreport(report=report)
        if report.when == 'teardown' or (parallel and report.when == '???'):
            session.config.hook.pytest_runtest_logfinish(
                nodeid=report.nodeid, location=report.location
            )
    output = cast(str, response.get('output', ''))
    if output:
        reporter = session.config.pluginmanager.hasplugin('terminalreporter')
        if reporter:
            session.config.get_terminal_writer().write(output)
        else:
            sys.stdout.write(output)
            sys.stdout.flush()


def parallel_reports(reports: List[pytest.TestReport]) -> List[pytest.TestReport]:
    """Reassemble interleaved xdist phases into complete individual executions."""
    pending: Dict[str, List[pytest.TestReport]] = {}
    result: List[pytest.TestReport] = []
    for report in reports:
        worker = cast(object, getattr(report, 'worker_id', None))
        if not isinstance(worker, str):
            raise WorkerError('xdist report is missing its worker ID')
        block = pending.setdefault(worker, [])
        block.append(report)
        if any(part.nodeid != report.nodeid for part in block):
            raise WorkerError('worker returned incomplete test phases')
        if report.when in ('teardown', '???'):
            if report.when == '???' and (
                not report.failed
                or [part.when for part in block[:-1]]
                not in ([], ['setup'], ['setup', 'call'])
            ):
                raise WorkerError('worker returned malformed crash phases')
            result.extend(block)
            del pending[worker]
    if pending:
        raise WorkerError('worker returned unterminated test phases')
    return result


def control_exception(
    error: BaseException, session: pytest.Session
) -> Optional[BaseException]:
    """Find a pytest or task exception masked by pool cleanup."""
    current: Optional[BaseException] = error.__context__
    while current is not None:
        if isinstance(
            current,
            (
                WorkerError,
                KeyboardInterrupt,
                SystemExit,
                pytest.exit.Exception,
                pytest.fail.Exception,
                pytest.UsageError,
                session.Failed,
            ),
        ):
            return current
        current = current.__context__
    return None


def kill_quietly(isolate: AbstractIsolate) -> None:
    """Best-effort isolate cleanup that must not mask the failure being reported."""
    try:
        isolate.kill()
    except Exception:  # noqa: BLE001 - cleanup failures stay secondary to the real error
        pass


class PreparationManager(AbstractManager):
    """Apply preparation commands with an explicit exit-code contract."""

    def __init__(self, manager: AbstractManager, preparation: List[str]) -> None:
        super().__init__(manager.path, manager.exclude, None, manager.packages)
        self.manager = manager
        self.preparation = preparation

    def read(self) -> bytes:
        return self.manager.read()

    def _get(
        self,
        state: bytes,
        token: AbstractToken = DefaultToken(),  # noqa: B008
    ) -> AbstractIsolate:
        # Required by the manager contract; the pool acquires isolates through
        # get(), which installs packages and tags preparation-stage failures.
        return self.manager._get(state, token=token)

    def get(
        self,
        state: bytes,
        token: AbstractToken = DefaultToken(),  # noqa: B008
    ) -> AbstractIsolate:
        try:
            isolate = self.manager.get(state, token=token)
        except BaseException as error:
            # Provisioning or installation failed before any preparation command.
            mark_preparation_stage(error)
            raise
        try:
            for instruction in self.preparation:
                result = isolate.run(instruction, token=token, exception=True)
                if result.returncode != 0:
                    raise NotSuccessfulRunError(
                        f'The preparation command {instruction!r} returned a nonzero or missing exit code.',
                        result,
                    )
        except NotSuccessfulRunError as error:
            kill_quietly(isolate)
            raise PreparationCommandFailedError(
                'Failed to execute the isolate preparation commands.'
            ) from error
        except BaseException as error:
            # The isolate or the backend failed while preparation commands were running.
            mark_preparation_stage(error, COMMANDS_PHASE)
            kill_quietly(isolate)
            raise
        return isolate


def select_manager(
    managers: Dict[str, AbstractManager], backend: str
) -> AbstractManager:
    if backend in managers:
        return managers[backend]
    if backend == 'temporary_directory' and 'directories' in managers:
        return managers['directories']
    raise pytest.UsageError(
        f'throngtest: unknown backend {backend!r}; available: {", ".join(sorted(managers))}'
    )


class Runner:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.collected_errors: List[str] = []

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.collected_errors.append(report.nodeid)

    def pytest_report_header(self) -> str:
        tests_per_shard = self.settings.tests_per_shard or 'auto'
        return f'throngtest: {self.settings.isolates} isolates, tests_per_shard={tests_per_shard}, backend={self.settings.backend}, distribution={self.settings.distribution}'

    @pytest.hookimpl(tryfirst=True)  # type: ignore[misc]  # pluggy's decorator exposes Any in its generic bound.
    def pytest_runtestloop(self, session: pytest.Session) -> bool:  # noqa: PLR0915
        if session.testsfailed and not cast(
            bool, session.config.getoption('continue_on_collection_errors')
        ):
            raise session.Interrupted(f'{session.testsfailed} errors during collection')
        if cast(bool, session.config.getoption('collectonly')) or not session.items:
            return True
        root = session.config.rootpath
        invocation = session.config.invocation_params.dir
        try:
            Path(os.path.realpath(root)).relative_to(Path(os.path.realpath(invocation)))
            snapshot_root = invocation
        except ValueError:
            snapshot_root = root
        try:
            directory = invocation.relative_to(snapshot_root)
        except ValueError:
            directory = Path()
        arguments = worker_arguments(
            session.config, root, invocation, directory, snapshot_root
        )
        nodeids = [item.nodeid for item in session.items]
        count = shard_count(
            len(nodeids), self.settings.tests_per_shard, self.settings.isolates
        )
        chunks = partition(nodeids, count, self.settings.distribution)
        scheduler = session.config.stash.get(NESTED_DIST, 'no')
        if session.config.stash.get(NESTED, False) and scheduler in (
            'loadfile',
            'loadscope',
            'loadgroup',
        ):
            if any(
                len(chunk) != len({nodeids[index] for index in chunk})
                for chunk in chunks
            ):
                raise pytest.UsageError(
                    f'throngtest: --keep-duplicates is not supported with nested --dist={scheduler} in one shard'
                )
        collection_fingerprint = (
            fingerprint(nodeids) if self.settings.check_fingerprints else None
        )
        shared_coverage = shared_local_coverage(self.settings.backend)
        enabled, targets, configurations = coverage_plan(
            session.config, self.settings.backend, snapshot_root
        )
        requests = build_requests(
            arguments,
            collection_fingerprint,
            len(chunks),
            self.settings.distribution,
            directory,
            enabled,
            targets,
            configurations,
        )
        jobs = build_jobs(requests, self.settings.python, bool(enabled))
        pool_size = min(self.settings.isolates, len(chunks))
        completed = 0
        next_shard = 0
        preserve_collect_duplicates = len(nodeids) != len(set(nodeids))
        seen_collect_reports: Dict[str, int] = Counter(
            repr((nodeid, 'failed')) for nodeid in self.collected_errors
        )
        try:
            try:
                managers = throng(
                    snapshot_root,
                    exclude=self.settings.exclude,
                    prepare=None,
                    packages=[*BASE_PACKAGES, *self.settings.packages],
                )
                manager = PreparationManager(
                    select_manager(managers, self.settings.backend),
                    self.settings.preparation,
                )
            except (
                KeyboardInterrupt,
                SystemExit,
                pytest.exit.Exception,
                pytest.fail.Exception,
                pytest.UsageError,
                session.Failed,
            ):
                raise
            except Exception as error:
                # A broken plugin registry never reached pool creation.
                raise backend_error(
                    error, 'building the backend registry', None, self.settings
                ) from error
            with ExitStack() as stack:
                stack.enter_context(
                    isolate_coverage_environment(
                        coverage_environment_needed(shared_coverage, enabled)
                    )
                )
                stack.enter_context(python_environment(self.settings.python))
                try:
                    pool = stack.enter_context(
                        manager.pool(
                            size=pool_size,
                            reuse=True,
                            infrastructure_retries=1,
                            exit_fast_if_exception=True,
                            indicate_fast_exit=False,
                        )
                    )
                except (
                    KeyboardInterrupt,
                    SystemExit,
                    pytest.exit.Exception,
                    pytest.UsageError,
                ):
                    raise
                except Exception as error:
                    raise backend_error(
                        error, 'creating pool', 0, self.settings
                    ) from error
                try:
                    for start in range(0, len(jobs), pool_size):
                        next_shard = start
                        for offset, results in enumerate(
                            pool.run_many(jobs[start : start + pool_size])
                        ):
                            index = start + offset
                            try:
                                response = interpret_result(
                                    requests[index], results, snapshot_root, nodeids
                                )
                                replay(
                                    session,
                                    response,
                                    [nodeids[item] for item in chunks[index]]
                                    if self.settings.check_fingerprints
                                    else None,
                                    session.config.stash.get(NESTED, False)
                                    and response.get('parallel') is True,
                                )
                                replay_collect_reports(
                                    session,
                                    response,
                                    seen_collect_reports,
                                    preserve_collect_duplicates,
                                )
                                replay_nested_errors(session, response)
                                if response['exitcode'] == 2:
                                    raise WorkerError(
                                        'worker was interrupted', exitcode=2
                                    )
                                if response['exitcode'] == 5:
                                    detail = '\n'.join(
                                        cast(
                                            List[str], response.get('nested_errors', [])
                                        )
                                    )
                                    raise WorkerError(
                                        f'worker exited with code 5: {detail}',
                                        exitcode=5,
                                    )
                            except (pytest.exit.Exception, pytest.fail.Exception):
                                raise
                            except WorkerError as error:
                                raise WorkerError(
                                    f'shard {index + 1} (backend={self.settings.backend}): {error}',
                                    exitcode=error.exitcode,
                                ) from error
                            except Exception as error:  # Third-party plugins may raise their own exception types.
                                raise WorkerError(
                                    f'shard {index + 1}: {error}'
                                ) from error
                            completed += len(cast(List[str], response['finished']))
                            next_shard = index + 1
                            if session.shouldfail:
                                raise session.Failed(session.shouldfail)
                            if session.shouldstop:
                                raise session.Interrupted(session.shouldstop)
                except (
                    KeyboardInterrupt,
                    SystemExit,
                    pytest.exit.Exception,
                    pytest.fail.Exception,
                    session.Failed,
                ):
                    raise
                except WorkerError:
                    raise
                except Exception as error:
                    raise backend_error(
                        error, 'executing shard', next_shard, self.settings
                    ) from error
        except WorkerError as error:
            pytest.exit(f'throngtest: {error}', returncode=error.exitcode)
        except (
            KeyboardInterrupt,
            SystemExit,
            pytest.exit.Exception,
            pytest.fail.Exception,
            pytest.UsageError,
            session.Failed,
        ):
            raise
        except Exception as error:
            original = control_exception(error, session)
            if isinstance(original, WorkerError):
                pytest.exit(f'throngtest: {original}', returncode=original.exitcode)
            if original is not None:
                raise original from error
            cleanup_error = backend_error(error, 'releasing pool', None, self.settings)
            pytest.exit(
                f'throngtest: {cleanup_error}', returncode=cleanup_error.exitcode
            )
        if not completed:
            session.testscollected = 0
        return True
