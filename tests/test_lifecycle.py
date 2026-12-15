import json
from pathlib import Path

import pytest


def test_single_shard_runs_all_tests_in_one_isolate(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Use one logical shard and one pool worker when all tests fit in it."""
    pytester.makepyfile(f"""
        import json, os
        from pathlib import Path
        import pytest
        observer = Path({str(tmp_path)!r})
        @pytest.mark.parametrize('index', range(4))
        def test_item(index):
            (observer / str(index)).write_text(json.dumps({{'pid': os.getpid(), 'cwd': str(Path.cwd())}}))
    """)
    result = pytester.runpytest_subprocess(
        '--isolates=4', '--tests-per-shard=4', '--backend=directories', timeout=30
    )
    result.assert_outcomes(passed=4)
    records = [json.loads((tmp_path / str(index)).read_text()) for index in range(4)]
    assert len({record['pid'] for record in records}) == 1
    assert len({record['cwd'] for record in records}) == 1
    assert all(not Path(record['cwd']).exists() for record in records)


def test_reused_isolate_runs_multiple_shards(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Run several logical shards sequentially in one reused pool isolate."""
    pytester.makepyfile(f"""
        from pathlib import Path
        import pytest
        observer = Path({str(tmp_path)!r})
        @pytest.mark.parametrize('index', range(3))
        def test_item(index):
            (observer / str(index)).write_text(str(Path.cwd()))
    """)
    result = pytester.runpytest_subprocess(
        '--isolates=1', '--tests-per-shard=1', '--backend=directories', timeout=30
    )
    result.assert_outcomes(passed=3)
    directories = {(tmp_path / str(index)).read_text() for index in range(3)}
    assert len(directories) == 1
    assert all(not Path(directory).exists() for directory in directories)


def test_session_fixture_runs_once_per_shard_when_isolate_reused(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Document that reused isolates still start a fresh pytest process per shard."""
    pytester.makeconftest(f"""
        from pathlib import Path
        import pytest
        observer = Path({str(tmp_path)!r})
        @pytest.fixture(scope='session', autouse=True)
        def session_resource():
            sessions = observer / 'sessions'
            sessions.mkdir(exist_ok=True)
            (sessions / str(len(list(sessions.iterdir())))).touch()
    """)
    pytester.makepyfile("""
        import pytest
        @pytest.mark.parametrize('index', range(3))
        def test_item(index): pass
    """)
    result = pytester.runpytest_subprocess(
        '--isolates=1', '--tests-per-shard=1', '--backend=directories', timeout=30
    )
    result.assert_outcomes(passed=3)
    assert len(list((tmp_path / 'sessions').iterdir())) == 3


def test_empty_shards_are_not_dispatched(
    pytester: pytest.Pytester, tmp_path: Path
) -> None:
    """Do not dispatch requested shards that have no nonempty file group."""
    pytester.makeconftest(f"""
        from pathlib import Path
        from throng.extensions.directories.isolate import DirectoriesIsolate

        original = DirectoriesIsolate.run
        def traced(self, command, *args, **kwargs):
            if 'from throngtest.worker import main' in command:
                with Path({str(tmp_path / 'dispatches')!r}).open('a') as stream:
                    stream.write(command + '\\n')
            return original(self, command, *args, **kwargs)
        DirectoriesIsolate.run = traced
    """)
    pytester.makepyfile(
        test_a='def test_a1(): pass\ndef test_a2(): pass',
        test_b='def test_b1(): pass\ndef test_b2(): pass',
    )
    result = pytester.runpytest_subprocess(
        '--isolates=4',
        '--tests-per-shard=1',
        '--distribution=files',
        '--backend=directories',
        timeout=30,
    )
    result.assert_outcomes(passed=4)
    assert len((tmp_path / 'dispatches').read_text().splitlines()) == 2
