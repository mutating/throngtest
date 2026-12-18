import json
import shlex
import sys
from pathlib import Path

import pytest


@pytest.fixture
def package_trace(pytester: pytest.Pytester, tmp_path: Path) -> Path:
    """Trace real manager lifecycles, replacing only the external pip command.

    Installation produces importable modules in each isolate without network
    access or changes to the developer's Python environment. Native install,
    scope, command failure policies, and cleanup still run unchanged.
    """
    pytester.makeconftest(f"""
        import json
        from pathlib import Path
        from typing import List, Optional, Union
        from uuid import uuid4
        from cantok import DefaultToken
        from throng import throng
        from throng.abstracts.results import SimpleRunResult
        from throng.extensions.local.manager import LocalManager
        from throng.extensions.local.isolate import LocalIsolate
        from throng.extensions.directories.manager import DirectoriesManager
        from throng.extensions.directories.isolate import DirectoriesIsolate

        observer = Path({str(tmp_path)!r})

        def record(isolate, operation, *values):
            with (observer / (isolate.trace_name + '.jsonl')).open('a') as stream:
                stream.write(json.dumps([operation, str(isolate.path), *values]) + '\\n')

        def observe(manager_class, isolate_class):
            original_get = manager_class._get
            original_install = isolate_class.install
            original_run = isolate_class._run
            original_kill = isolate_class.kill

            def get(self, state, token=DefaultToken()):
                assert self.path.is_absolute()
                isolate = original_get(self, state, token=token)
                isolate.trace_name = uuid4().hex
                record(isolate, 'get')
                return isolate

            def install(self, *packages, token=DefaultToken()):
                record(self, 'install', list(packages))
                return original_install(self, *packages, token=token)

            def run(self, command, token=DefaultToken()):
                record(self, 'run', command)
                if command.startswith('pip install '):
                    package = command[len('pip install '):]
                    failure = observer / 'fail'
                    if failure.exists() and failure.read_text() == package:
                        return SimpleRunResult(False, 17, 'installer stdout', 'installer stderr')
                    if package not in ('pytest', 'throngtest'):
                        module = package.split('==')[0]
                        (self.path / (module + '.py')).write_text('VALUE = 42\\n')
                    return SimpleRunResult(True, 0)
                return original_run(self, command, token=token)

            def kill(self):
                if hasattr(self, 'trace_name') and not getattr(self, 'trace_killed', False):
                    record(self, 'kill')
                    self.trace_killed = True
                return original_kill(self)

            manager_class._get = get
            isolate_class.install = install
            isolate_class._run = run
            isolate_class.kill = kill

        observe(LocalManager, LocalIsolate)
        observe(DirectoriesManager, DirectoriesIsolate)

        @throng.plugin(unique=True)
        def custom(path: Union[str, Path] = '.', exclude: Optional[List[str]] = None,
                   prepare: Optional[List[str]] = None, packages: Optional[List[str]] = None) -> DirectoriesManager:
            # The runner delegates preparation to the manager, so it must pass
            # the configured list through rather than preparing each isolate.
            return DirectoriesManager(path, exclude, prepare, packages)
    """)
    return tmp_path


@pytest.mark.parametrize('source', ['cli', 'cli_separate', 'environment', 'toml'])
@pytest.mark.parametrize('backend', ['local', 'directories', 'custom'])
def test_packages_precede_preparation_and_tests(
    pytester: pytest.Pytester,
    backend: str,
    package_trace: Path,
    monkeypatch: pytest.MonkeyPatch,
    source: str,
) -> None:
    """Install the runtime and configured list once per isolate, before preparation.

    Invoking from a subdirectory checks that installation still uses the root.
    The controller collects without the new modules; preparation imports both,
    then worker collection imports them before the selected tests execute.
    """
    packages = ['dependency_a==1.0', 'dependency_b==2.0']
    preparation = shlex.join(
        [
            sys.executable,
            '-c',
            'import dependency_a, dependency_b; from pathlib import Path; Path("ready").write_text(str(dependency_a.VALUE + dependency_b.VALUE)); print("prepared packages")',
        ]
    )
    pytester.makeini('[pytest]')
    child = pytester.path / 'sub directory'
    child.mkdir()
    (child / 'test_dependencies.py').write_text("""
import pytest
from pathlib import Path
from throngtest.settings import WORKER

def pytest_generate_tests(metafunc):
    if metafunc.config.stash.get(WORKER, False):
        import dependency_a, dependency_b
        assert dependency_a.VALUE + dependency_b.VALUE == 84

@pytest.mark.parametrize('number', range(4))
def test_installed(number):
    assert Path.cwd().name == 'sub directory'
    assert (Path.cwd().parent / 'ready').read_text() == '84'
""")
    arguments = [
        '--isolates=2',
        f'--backend={backend}',
        '--preparation=' + json.dumps([preparation]),
    ]
    if source == 'cli':
        arguments.append('--packages=' + json.dumps(packages))
    elif source == 'cli_separate':
        arguments.extend(['--packages', json.dumps(packages)])
    elif source == 'environment':
        monkeypatch.setenv('THRONGTEST_PACKAGES', json.dumps(packages))
    else:
        pytester.makepyprojecttoml(
            '[tool.throngtest]\npackages = ' + json.dumps(packages)
        )
    monkeypatch.chdir(child)
    result = pytester.runpytest_subprocess(*arguments, timeout=30)
    result.assert_outcomes(passed=4)
    traces = [
        list(map(json.loads, path.read_text().splitlines()))
        for path in package_trace.glob('*.jsonl')
    ]
    assert len(traces) == 2
    for trace in traces:
        assert trace[0][0] == 'get'
        assert trace[1][0] == 'install'
        installed = ['pytest', 'throngtest', *packages]
        assert trace[1][2] == installed
        commands = [
            row[2]
            for row in trace
            if row[0] == 'run'
            and 'throngtest.coverage_transport import export' not in row[2]
        ]
        assert commands[:-1] == ['pip install ' + package for package in installed] + [
            preparation
        ]
        assert len(commands) == 6
        assert 'from throngtest.worker import main' in commands[-1]
        assert trace[-1][0] == 'kill'
        assert Path(trace[0][1]).exists() == (backend == 'local')


@pytest.mark.parametrize('failed_package', ['pytest', 'throngtest', 'broken==1.0'])
def test_installation_failure_stops_preparation_and_reports_output(
    pytester: pytest.Pytester, backend: str, package_trace: Path, failed_package: str
) -> None:
    """Expose the failing installer result and clean up without starting later work."""
    (package_trace / 'fail').write_text(failed_package)
    pytester.makepyfile('def test_never(): assert False')
    packages = ['dependency_a==1.0', 'broken==1.0', 'must_not_install']
    result = pytester.runpytest_subprocess(
        '--isolates=1',
        f'--backend={backend}',
        '--packages=' + json.dumps(packages),
        '--preparation=["must not execute"]',
        timeout=30,
    )
    assert result.ret == pytest.ExitCode.INTERNAL_ERROR
    output = result.stdout.str() + result.stderr.str()
    assert f'shard 1 (backend={backend}): installing packages failed' not in output
    assert (
        f'shard 1 (backend={backend}): isolate preparation failed while installing packages'
        in output
    )
    assert (
        'throngtest installs these packages in each isolate: pytest, throngtest, dependency_a==1.0, broken==1.0, must_not_install'
        in output
    )
    for detail in (
        failed_package,
        'InterruptedInstallationError',
        'CannotInstallDependencyError',
        'command exit code: 17',
        'installer stdout',
        'installer stderr',
        'technical: InterruptedInstallationError -> CannotInstallDependencyError',
    ):
        assert detail in output
    trace = list(
        map(json.loads, next(package_trace.glob('*.jsonl')).read_text().splitlines())
    )
    installed = ['pytest', 'throngtest', *packages]
    assert [row[2] for row in trace if row[0] == 'run'] == [
        'pip install ' + package
        for package in installed[: installed.index(failed_package) + 1]
    ]
    assert trace[-1][0] == 'kill'
    assert Path(trace[0][1]).exists() == (backend == 'local')


@pytest.mark.parametrize(
    ('arguments', 'exitcode'),
    [
        (('--isolates=0',), pytest.ExitCode.OK),
        (('--collect-only',), pytest.ExitCode.OK),
        (('-k', 'not test_ok'), pytest.ExitCode.NO_TESTS_COLLECTED),
    ],
)
def test_packages_are_not_installed_without_isolates(
    pytester: pytest.Pytester,
    package_trace: Path,
    arguments: tuple,
    exitcode: pytest.ExitCode,
) -> None:
    """Do not allocate environments or install packages when no isolate is needed."""
    pytester.makepyfile('def test_ok(): pass')
    result = pytester.runpytest_subprocess(
        *arguments, '--packages=["must_not_install"]', timeout=30
    )
    assert result.ret == exitcode
    assert not list(package_trace.glob('*.jsonl'))


@pytest.mark.parametrize('empty_override', [False, True])
def test_empty_packages_still_install_runtime(
    pytester: pytest.Pytester, backend: str, package_trace: Path, empty_override: bool
) -> None:
    """Install pytest and throngtest with default or explicitly empty packages."""
    pytester.makepyfile('def test_ok(): pass')
    arguments = []
    if empty_override:
        pytester.makepyprojecttoml('[tool.throngtest]\npackages = ["must_not_install"]')
        arguments.append('--packages=[]')
    result = pytester.runpytest_subprocess(
        '--isolates=1', f'--backend={backend}', *arguments, timeout=30
    )
    result.assert_outcomes(passed=1)
    trace = list(
        map(json.loads, next(package_trace.glob('*.jsonl')).read_text().splitlines())
    )
    assert trace[1][0] == 'install'
    assert trace[1][2] == ['pytest', 'throngtest']
    commands = [
        row[2]
        for row in trace
        if row[0] == 'run'
        and 'throngtest.coverage_transport import export' not in row[2]
    ]
    assert commands[:-1] == ['pip install pytest', 'pip install throngtest']
    assert 'from throngtest.worker import main' in commands[-1]


def test_bootstrap_does_not_spawn_pip_in_other_scenarios(
    pytester: pytest.Pytester, backend: str
) -> None:
    """Keep four-isolate scenarios independent of installer startup time."""
    pytester.makeconftest("""
        import sys
        from pathlib import Path

        def reject_pip(event, arguments):
            if event == 'subprocess.Popen':
                command = arguments[1]
                executable = command.split()[0] if isinstance(command, str) else command[0]
                if Path(executable).stem == 'pip':
                    raise AssertionError('unexpected pip subprocess in an integration scenario')

        sys.addaudithook(reject_pip)
    """)
    pytester.makepyfile(
        'import pytest\n@pytest.mark.parametrize("number", range(4))\ndef test_ok(number): pass'
    )
    pytester.runpytest_subprocess(
        '--isolates=4', f'--backend={backend}', timeout=30
    ).assert_outcomes(passed=4)


@pytest.mark.usefixtures('real_pip')
def test_runtime_installation_with_real_pip(
    pytester: pytest.Pytester, backend: str, tmp_path: Path
) -> None:
    """Exercise real offline pip once per backend, with one isolate."""
    pytester.makeconftest(f"""
        import json
        from pathlib import Path
        from throng.extensions.local.isolate import LocalIsolate
        from throng.extensions.directories.isolate import DirectoriesIsolate

        def observe(cls):
            original = cls._run
            def run(self, command, *args, **kwargs):
                result = original(self, command, *args, **kwargs)
                if command in ('pip install pytest', 'pip install throngtest'):
                    with Path({str(tmp_path / 'pip.jsonl')!r}).open('a') as stream:
                        stream.write(json.dumps([command, result.returncode, result.stdout]) + '\\n')
                return result
            cls._run = run

        observe(LocalIsolate)
        observe(DirectoriesIsolate)
    """)
    pytester.makepyfile('def test_ok(): pass')
    pytester.runpytest_subprocess(
        '--isolates=1', f'--backend={backend}', timeout=60
    ).assert_outcomes(passed=1)
    installations = [
        json.loads(line) for line in (tmp_path / 'pip.jsonl').read_text().splitlines()
    ]
    assert [command for command, _, _ in installations] == [
        'pip install pytest',
        'pip install throngtest',
    ]
    assert all(code == 0 and output for _, code, output in installations)


def test_installed_dependencies_do_not_turn_test_failures_into_backend_errors(
    pytester: pytest.Pytester, backend: str, package_trace: Path
) -> None:
    """Preserve pytest's exit code, reports, and cleanup after installing dependencies."""
    pytester.makepyfile(
        'def test_failure():\n    import dependency_a\n    assert dependency_a.VALUE == 0'
    )
    result = pytester.runpytest_subprocess(
        '--isolates=1',
        f'--backend={backend}',
        '--packages=["dependency_a==1.0"]',
        '--junitxml=result.xml',
        timeout=30,
    )
    result.assert_outcomes(failed=1)
    assert result.ret == pytest.ExitCode.TESTS_FAILED
    assert 'assert 42 == 0' in result.stdout.str()
    assert 'NotSuccessfulRunError' not in result.stdout.str() + result.stderr.str()
    assert '<failure' in (pytester.path / 'result.xml').read_text()
    trace = list(
        map(json.loads, next(package_trace.glob('*.jsonl')).read_text().splitlines())
    )
    assert trace[-1][0] == 'kill'
