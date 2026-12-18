import json
import shlex
import sys
from pathlib import Path
from typing import ClassVar, List, Optional, cast

import pytest
from throng import AbstractManager
from throng.abstracts.results import SimpleRunResult
from throng.errors import (
    CannotInstallDependencyError,
    NotSuccessfulRunError,
    PreparationCommandFailedError,
)

from throngtest.runner import PreparationManager, backend_error
from throngtest.settings import Settings


def python_command(source: str) -> str:
    return shlex.join([sys.executable, '-c', source])


@pytest.mark.parametrize('source', ['cli', 'cli_separate', 'environment', 'toml'])
def test_preparation_runs_in_order_in_every_isolate(
    pytester: pytest.Pytester,
    backend: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    """Run preparation once per isolate, in order, before starting its pytest process.

    Wrappers trace real backend calls per isolate, and the second command
    depends on the first command's marker. Invoking pytest from a subdirectory
    also checks preparation at the project root and test execution from the
    invocation directory.
    """
    commands = [
        python_command(
            "from pathlib import Path; Path('first marker').write_text('ready'); print('preparation stdout')"
        ),
        python_command(
            "import sys; from pathlib import Path; assert Path('first marker').read_text() == 'ready'; Path('second marker').write_text('prepared'); print('preparation stderr', file=sys.stderr)"
        ),
    ]
    pytester.makeini('[pytest]')
    pytester.makeconftest(f"""
        import json
        from pathlib import Path
        from uuid import uuid4
        from throng.extensions.local.isolate import LocalIsolate
        from throng.extensions.directories.isolate import DirectoriesIsolate
        from throngtest.settings import WORKER

        def observe(cls):
            original = cls.run
            def traced(self, command, *args, **kwargs):
                if not hasattr(self, '_trace_name'):
                    self._trace_name = uuid4().hex
                path = Path({str(tmp_path)!r}) / self._trace_name
                with path.open('a') as stream:
                    stream.write(json.dumps([cls.__name__, command]) + '\\n')
                return original(self, command, *args, **kwargs)
            cls.run = traced
        observe(LocalIsolate)
        observe(DirectoriesIsolate)

        def pytest_sessionstart(session):
            if session.config.stash.get(WORKER, False):
                assert (session.config.rootpath / 'second marker').read_text() == 'prepared'
    """)
    child = pytester.path / 'nested'
    child.mkdir()
    (child / 'test_example.py').write_text("""
from pathlib import Path
import pytest
@pytest.mark.parametrize('index', range(4))
def test_prepared(index):
    assert (Path.cwd().parent / 'second marker').read_text() == 'prepared'
""")
    arguments = ['--isolates=2', f'--backend={backend}']
    if source == 'cli':
        arguments.append('--preparation=' + json.dumps(commands))
    elif source == 'cli_separate':
        arguments.extend(['--preparation', json.dumps(commands)])
    elif source == 'environment':
        monkeypatch.setenv('THRONGTEST_PREPARATION', json.dumps(commands))
    else:
        pytester.makepyprojecttoml(
            '[tool.throngtest]\npreparation = ' + json.dumps(commands)
        )
    monkeypatch.chdir(child)
    result = pytester.runpytest_subprocess(*arguments, timeout=30)
    result.assert_outcomes(passed=4)
    traces = [path.read_text().splitlines() for path in tmp_path.iterdir()]
    assert len(traces) == 2
    expected_class = 'LocalIsolate' if backend == 'local' else 'DirectoriesIsolate'
    for trace in traces:
        calls = [
            json.loads(line)
            for line in trace
            if 'throngtest.coverage_transport import export' not in line
        ]
        assert len(calls) == 5
        assert [call[0] for call in calls] == [expected_class] * 5
        assert [call[1] for call in calls[:2]] == [
            'pip install pytest',
            'pip install throngtest',
        ]
        assert [call[1] for call in calls[2:4]] == commands
        assert 'from throngtest.worker import main' in calls[4][1]
    assert (pytester.path / 'second marker').exists() == (backend == 'local')


def test_preparation_runs_once_per_reused_isolate(pytester: pytest.Pytester) -> None:
    """Do not repeat manager preparation for every shard in one isolate."""
    preparation = python_command(
        "from pathlib import Path; assert not Path('prepared').exists(); Path('prepared').write_text('ok')"
    )
    pytester.makepyfile("""
        import pytest
        @pytest.mark.parametrize('index', range(3))
        def test_item(index): pass
    """)
    result = pytester.runpytest_subprocess(
        '--isolates=1',
        '--tests-per-shard=1',
        '--backend=directories',
        '--preparation=' + json.dumps([preparation]),
        timeout=30,
    )
    result.assert_outcomes(passed=3)


def test_preparation_failure_stops_shards_and_tests(
    pytester: pytest.Pytester, backend: str, tmp_path: Path
) -> None:
    """Stop on the first preparation failure, retain failure diagnostics, and clean up.

    The manager owns preparation now, so successful earlier output is not
    forwarded. The failing command's output and return code must still reach
    the controller through the exception chain.
    """
    directory = tmp_path / 'directory'
    forbidden = tmp_path / 'must-not-run'
    commands = [
        python_command(
            f"from pathlib import Path; Path({str(directory)!r}).write_text(str(Path.cwd())); print('earlier preparation output')"
        ),
        python_command(
            "import sys; print('failed preparation stdout'); print('failed preparation stderr', file=sys.stderr); sys.exit(7)"
        ),
        python_command(f'from pathlib import Path; Path({str(forbidden)!r}).touch()'),
    ]
    pytester.makepyfile(
        f'from pathlib import Path\ndef test_never(): Path({str(forbidden)!r}).touch()'
    )
    result = pytester.runpytest_subprocess(
        '--isolates=1',
        f'--backend={backend}',
        '--preparation=' + json.dumps(commands),
        timeout=30,
    )
    assert result.ret == pytest.ExitCode.INTERNAL_ERROR
    output = result.stdout.str() + result.stderr.str()
    assert 'isolate preparation failed while running preparation commands' in output
    assert 'sys.exit(7)' in output
    assert 'command exit code: 7' in output
    assert 'failed preparation stdout' in output
    assert 'failed preparation stderr' in output
    assert not forbidden.exists()
    assert Path(directory.read_text()).exists() == (backend == 'local')


@pytest.mark.parametrize(
    ('arguments', 'exitcode'),
    [
        (('--isolates=0',), pytest.ExitCode.OK),
        (('--collect-only',), pytest.ExitCode.OK),
        (('-k', 'not test_ok'), pytest.ExitCode.NO_TESTS_COLLECTED),
    ],
)
def test_preparation_is_not_run_without_isolates(
    pytester: pytest.Pytester,
    tmp_path: Path,
    arguments: tuple,
    exitcode: pytest.ExitCode,
) -> None:
    """Skip preparation when isolates are disabled, only collecting, or no tests are selected."""
    marker = tmp_path / 'must-not-run'
    commands = [
        python_command(f'from pathlib import Path; Path({str(marker)!r}).touch()')
    ]
    pytester.makepyfile('def test_ok(): pass')
    result = pytester.runpytest_subprocess(
        *arguments, '--preparation=' + json.dumps(commands), timeout=30
    )
    assert result.ret == exitcode
    assert not marker.exists()


@pytest.mark.parametrize('returncode', [7, None])
def test_preparation_manager_requires_zero_exit_code(returncode: Optional[int]) -> None:
    """Keep the exit-code contract for backends with a permissive success flag."""

    class Isolate:
        def __init__(self) -> None:
            self.killed = False

        def run(self, _instruction: str, **_kwargs: object) -> SimpleRunResult:
            return SimpleRunResult(True, returncode, 'prep stdout', 'prep stderr')

        def kill(self) -> None:
            self.killed = True

    class Manager:
        path = Path()
        exclude: ClassVar[List[str]] = []
        packages: ClassVar[List[str]] = []

        def __init__(self) -> None:
            self.isolate = Isolate()

        def get(self, _state: bytes, **_kwargs: object) -> Isolate:
            return self.isolate

        def _get(self, _state: bytes, **_kwargs: object) -> Isolate:
            return self.isolate

        def read(self) -> bytes:
            return b''

    manager = Manager()
    wrapper = PreparationManager(cast(AbstractManager, manager), ['prepare'])
    assert wrapper._get(b'') is manager.isolate
    assert wrapper.read() == b''
    with pytest.raises(PreparationCommandFailedError) as caught:
        wrapper.get(b'')
    assert isinstance(caught.value.__cause__, NotSuccessfulRunError)
    assert caught.value.__cause__.result.returncode == returncode
    assert manager.isolate.killed


def test_preparation_manager_returns_prepared_isolate() -> None:
    """Return the isolate when all preparation commands succeed."""

    class Isolate:
        def run(self, _instruction: str, **_kwargs: object) -> SimpleRunResult:
            return SimpleRunResult(True, 0)

        def kill(self) -> None:
            pass

    class Manager:
        path = Path()
        exclude: ClassVar[List[str]] = []
        packages: ClassVar[List[str]] = []

        def __init__(self) -> None:
            self.isolate = Isolate()

        def get(self, _state: bytes, **_kwargs: object) -> Isolate:
            return self.isolate

        def _get(self, _state: bytes, **_kwargs: object) -> Isolate:
            return self.isolate

        def read(self) -> bytes:
            return b''

    manager = Manager()
    assert (
        PreparationManager(cast(AbstractManager, manager), ['prepare']).get(b'')
        is manager.isolate
    )


def test_preparation_manager_kills_isolate_on_unexpected_error() -> None:
    """Kill the isolate when preparation raises something other than a failed command."""

    class Isolate:
        def __init__(self) -> None:
            self.killed = False

        def run(self, _instruction: str, **_kwargs: object) -> SimpleRunResult:
            raise RuntimeError('backend exploded')

        def kill(self) -> None:
            self.killed = True

    class Manager:
        path = Path()
        exclude: ClassVar[List[str]] = []
        packages: ClassVar[List[str]] = []

        def __init__(self) -> None:
            self.isolate = Isolate()

        def get(self, _state: bytes, **_kwargs: object) -> Isolate:
            return self.isolate

        def _get(self, _state: bytes, **_kwargs: object) -> Isolate:
            return self.isolate

        def read(self) -> bytes:
            return b''

    manager = Manager()
    with pytest.raises(RuntimeError, match='backend exploded'):
        PreparationManager(cast(AbstractManager, manager), ['prepare']).get(b'')
    assert manager.isolate.killed


def test_backend_error_infers_preparation_stage_and_retains_result() -> None:
    """Expose throng's preparation failure, command output, and exit code."""
    failure = SimpleRunResult(False, 12, 'native stdout', 'native stderr')
    preparation = PreparationCommandFailedError(
        'Failed to execute the isolate preparation commands.'
    )
    preparation.__cause__ = NotSuccessfulRunError('Command failed.', failure)
    settings = Settings(_sources=[])
    settings.backend = 'probe'
    error = backend_error(preparation, 'executing shard', 0, settings)
    message = str(error)
    assert (
        'shard 1 (backend=probe): isolate preparation failed while running preparation commands'
        in message
    )
    assert 'Command failed.' in message
    assert (
        'technical: PreparationCommandFailedError -> NotSuccessfulRunError' in message
    )
    assert 'command exit code: 12' in message
    assert 'command stdout:\n  native stdout' in message
    assert 'command stderr:\n  native stderr' in message


@pytest.mark.parametrize('returncode', [0, 9, None])
@pytest.mark.parametrize('output', [False, True])
def test_backend_error_retains_preparation_result(
    returncode: Optional[int], output: bool
) -> None:
    """Keep optional result fields even for zero or missing process exit codes."""
    failure = SimpleRunResult(
        False,
        returncode,
        'failed stdout' if output else None,
        'failed stderr' if output else None,
    )
    be = NotSuccessfulRunError('backend failure', failure)
    settings = Settings(_sources=[])
    error = backend_error(be, 'preparing isolate', 2, settings)
    message = str(error)
    assert 'shard 3 (backend=directories): preparing isolate failed' in message
    assert 'backend failure' in message
    assert f'command exit code: {returncode}' in message
    if output:
        assert (
            'command stdout:\n  failed stdout\ncommand stderr:\n  failed stderr'
            in message
        )
    else:
        assert 'command stdout:\n  (empty)\ncommand stderr:\n  (empty)' in message


@pytest.mark.parametrize('with_result', [False, True])
def test_backend_error_preserves_nested_installation_errors(with_result: bool) -> None:
    """Retain result-bearing causes through both third-party and project wrappers."""
    failure = CannotInstallDependencyError(
        'missing dependency',
        SimpleRunResult(False, 8, 'install stdout', 'install stderr')
        if with_result
        else None,
    )
    error = RuntimeError('remote setup failed')
    error.__cause__ = failure
    settings = Settings(_sources=[])
    worker_error = backend_error(error, 'executing shard', 0, settings)
    message = str(worker_error)
    assert (
        'shard 1 (backend=directories): isolate preparation failed while installing packages'
        in message
    )
    assert (
        'throngtest installs these packages in each isolate: pytest, throngtest'
        in message
    )
    assert 'missing dependency' in message
    assert ('command exit code: 8' in message) == with_result
    assert ('install stdout' in message) == with_result
    assert ('install stderr' in message) == with_result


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
