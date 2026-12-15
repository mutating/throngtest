import warnings
from pathlib import Path
from types import SimpleNamespace
from typing import Dict, List, cast

import pytest

from throngtest.protocol import Request, decode, encode, read_response
from throngtest.settings import WORKER
from throngtest.worker import Worker, main as worker_main
from throngtest.xdist import NESTED, Shard, suspend


def test_worker_receives_nested_collection_failure() -> None:
    """Keep xdist's collection output even when the nested node also crashes."""
    worker = Worker(Request([], None, 1, 'tests', 0, 'marker:', '.'), '/tmp')
    node = SimpleNamespace(
        workeroutput={'throngtest_collection': ['test.py::new']},
        gateway=SimpleNamespace(id='gw0'),
    )
    worker.pytest_testnodedown(node, error=RuntimeError('crashed'))
    assert worker.collection == ['test.py::new']
    assert worker.crashed
    assert 'crashed' in worker.nested_errors[0]


def test_worker_hooks_cover_xdist_manifest_and_configuration(tmp_path: Path) -> None:
    """Exercise the remaining worker hook paths directly."""
    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    worker = Worker(request, str(tmp_path))
    early = SimpleNamespace(stash={})
    worker.pytest_load_initial_conftests(cast(pytest.Config, early))
    assert early.stash[WORKER] is True

    node = SimpleNamespace(workerinput={}, gateway=SimpleNamespace(id='gw0'))
    worker.pytest_configure_node(node)
    assert worker.parallel is True
    assert 'throngtest' in node.workerinput

    manifest = tmp_path / 'manifest'
    manifest.write_text(encode({'assigned': ['test.py::a'], 'ids': ['gw0']}))
    worker.pytest_xdist_node_collection_finished(
        SimpleNamespace(workerinput={'throngtest_manifest': str(manifest)})
    )
    assert worker.assigned == ['test.py::a']
    assert worker.names == {'gw0': 'test.py::a'}

    config = SimpleNamespace(option=SimpleNamespace(xmlpath='old.xml', basetemp='old'))
    worker.pytest_configure(cast(pytest.Config, config))
    assert config.option.xmlpath is None
    assert config.option.basetemp == str(tmp_path)

    reporter = SimpleNamespace(_tw='old')
    session_config = SimpleNamespace(
        pluginmanager=SimpleNamespace(get_plugin=lambda _name: reporter)
    )
    worker.pytest_sessionstart(
        cast(pytest.Session, SimpleNamespace(config=session_config))
    )
    assert reporter._tw != 'old'

    failing = Request([], 'wrong', 1, 'tests', 0, 'marker:', '.')
    shard = Worker(failing, str(tmp_path))
    session = cast(
        pytest.Session,
        SimpleNamespace(
            config=SimpleNamespace(
                getoption=lambda _name, **_kwargs: False, workeroutput={}
            ),
            items=[SimpleNamespace(nodeid='test.py::new')],
        ),
    )
    with pytest.raises(pytest.UsageError, match='collection differs'):
        shard.pytest_collection_finish(session)
    assert shard.collection == ['test.py::new']


def test_worker_serializes_reports_and_warnings() -> None:
    """Serialize test reports, collect reports, finishes, and warnings."""
    worker = Worker(Request([], None, 1, 'tests', 0, 'marker:', '.'), '/tmp')
    gateway = SimpleNamespace(id='gw1')
    worker.config = cast(
        pytest.Config,
        SimpleNamespace(
            hook=SimpleNamespace(
                pytest_report_to_serializable=lambda **_kwargs: {
                    'node': SimpleNamespace(gateway=gateway),
                    'nodeid': 'test.py::a',
                    'when': 'call',
                },
            )
        ),
    )
    worker.pytest_runtest_logreport(
        cast(pytest.TestReport, SimpleNamespace(nodeid='test.py::a', when='???'))
    )
    assert worker.finished == ['test.py::a']
    assert worker.reports[0]['worker_id'] == 'gw1'

    collect = SimpleNamespace(failed=True, longrepr='boom')
    worker.config = cast(
        pytest.Config,
        SimpleNamespace(
            hook=SimpleNamespace(
                pytest_report_to_serializable=lambda **_kwargs: {
                    '$report_type': 'CollectReport',
                    'nodeid': 'test.py::b',
                },
            )
        ),
    )
    worker.pytest_collectreport(cast(pytest.CollectReport, collect))
    assert worker.collect_reports == [
        {'$report_type': 'CollectReport', 'nodeid': 'test.py::b'}
    ]
    worker.pytest_runtest_logfinish('test.py::a')
    assert worker.finished == ['test.py::a', 'test.py::a']
    worker.pytest_warning_recorded(
        cast(
            warnings.WarningMessage,
            SimpleNamespace(message='w', category=UserWarning, filename='f', lineno=1),
        ),
        when='runtest',
        nodeid='test.py::a',
    )
    worker.pytest_warning_recorded(
        cast(
            warnings.WarningMessage,
            SimpleNamespace(
                message='ignored', category=UserWarning, filename='f', lineno=1
            ),
        ),
        when='collect',
        nodeid='test.py::a',
    )
    assert worker.warnings[0]['category'] == 'UserWarning'
    assert len(worker.warnings) == 1


def test_worker_sessionstart_without_terminal_reporter() -> None:
    """Leave session startup alone when the terminal reporter is absent."""
    worker = Worker(Request([], None, 1, 'tests', 0, 'marker:', '.'), '/tmp')
    config = SimpleNamespace(
        pluginmanager=SimpleNamespace(get_plugin=lambda _name: None)
    )
    worker.pytest_sessionstart(cast(pytest.Session, SimpleNamespace(config=config)))


def test_worker_selects_its_shard_and_records_collection_errors() -> None:
    """Apply the shard slice and retain failed collect reports."""
    worker = Worker(Request([], None, 2, 'tests', 0, 'marker:', '.'), '/tmp')
    session = cast(
        pytest.Session,
        SimpleNamespace(
            config=SimpleNamespace(getoption=lambda _name, **_kwargs: False),
            items=[
                SimpleNamespace(nodeid='test.py::a'),
                SimpleNamespace(nodeid='test.py::b'),
            ],
        ),
    )
    worker.pytest_collection_finish(session)
    assert worker.assigned == ['test.py::a']
    assert session.testscollected == 1
    worker.pytest_collectreport(
        cast(
            pytest.CollectReport,
            SimpleNamespace(failed=True, longrepr='collection boom'),
        )
    )
    assert 'collection boom' in worker.error


def test_shard_rejects_fingerprint_mismatch() -> None:
    """Publish the isolate collection before raising a fingerprint mismatch."""
    request = Request([], 'wrong-fingerprint', 1, 'tests', 0, 'marker:', '.')
    shard = Shard(request)
    config = SimpleNamespace(workeroutput={}, getoption=lambda _name, **_kwargs: False)
    session = cast(
        pytest.Session,
        SimpleNamespace(config=config, items=[SimpleNamespace(nodeid='test.py::new')]),
    )
    with pytest.raises(pytest.UsageError, match='collection differs'):
        shard.pytest_collection_finish(session)
    assert config.workeroutput['throngtest_collection'] == ['test.py::new']


def test_suspend_leaves_inactive_xdist_alone() -> None:
    """Do not alter pytest when xdist is not explicitly enabled."""
    config = SimpleNamespace(
        stash={},
        option=SimpleNamespace(numprocesses=None, dist='no', distload=False),
        getoption=lambda _name, default=None: default,
    )
    suspend(cast(pytest.Config, config))
    assert config.stash[NESTED] is False
    assert config.option.numprocesses is None


@pytest.mark.parametrize(
    ('values', 'message'),
    [
        ({'looponfail': True}, 'looponfail'),
        ({'numprocesses': 2, 'dist': 'each'}, 'dist=each'),
        ({'numprocesses': 2, 'dist': 'load', 'tx': ['popen']}, 'tx'),
        ({'numprocesses': 2, 'dist': 'load', 'px': 'id'}, 'px'),
    ],
)
def test_suspend_rejects_unsupported_nested_modes(
    values: Dict[str, object], message: str
) -> None:
    """Reject nested xdist modes that cannot run inside one isolate."""
    config = SimpleNamespace(
        stash={},
        option=SimpleNamespace(numprocesses=2, dist='load', distload=False),
        getoption=lambda name, default=None: values.get(name, default),
    )
    with pytest.raises(pytest.UsageError, match=message):
        suspend(cast(pytest.Config, config))


def test_suspend_disables_outer_xdist_and_loadgroup_keeps_plugins() -> None:
    """Disable the nested runner and preserve third-party loadgroup modifications."""
    config = SimpleNamespace(
        stash={},
        option=SimpleNamespace(numprocesses=2, dist='load', distload=False),
        getoption=lambda name, default=None: {'numprocesses': 2, 'dist': 'load'}.get(
            name, default
        ),
    )
    suspend(cast(pytest.Config, config))
    assert config.option.numprocesses == 0
    assert config.option.dist == 'no'
    assert config.stash[NESTED] is True

    called: List[Dict[str, object]] = []
    shard = Shard(Request([], None, 1, 'tests', 0, 'marker:', '.'))
    items = [cast(pytest.Item, SimpleNamespace(nodeid='test.py::a'))]
    pluginmanager = SimpleNamespace(
        get_plugins=lambda: [object()],
        subset_hook_caller=lambda *_args, **_kwargs: lambda **kwargs: called.append(
            kwargs
        ),
    )
    config = SimpleNamespace(
        option=SimpleNamespace(loadgroup=True),
        getoption=lambda _name, **_kwargs: True,
        pluginmanager=pluginmanager,
    )
    generator = shard.pytest_collection_modifyitems(
        cast(pytest.Session, SimpleNamespace()), cast(pytest.Config, config), items
    )
    next(generator)
    with pytest.raises(StopIteration):
        generator.send(None)
    assert config.option.loadgroup is True
    assert shard.original == {id(items[0]): 'test.py::a'}
    assert called
    assert called[0]['items'] is items


def test_shard_finish_writes_assignment_manifest(tmp_path: Path) -> None:
    """Publish the selected shard and its xdist-worker node IDs."""
    manifest = tmp_path / 'manifest'
    config = SimpleNamespace(
        workerinput={'throngtest_manifest': str(manifest)},
        getoption=lambda _name, **_kwargs: False,
    )
    session = cast(
        pytest.Session,
        SimpleNamespace(
            config=config,
            items=[
                SimpleNamespace(nodeid='test.py::a'),
                SimpleNamespace(nodeid='test.py::b'),
            ],
        ),
    )
    Shard(Request([], None, 2, 'tests', 0, 'marker:', '.')).pytest_collection_finish(
        session
    )
    data = decode(manifest.read_text())
    assert data['assigned'] == ['test.py::a']
    assert data['ids'] == ['test.py::a']


def test_worker_main_reports_parallel_collection_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Turn a nested collection failure into an interrupted worker status."""

    class FakeWorker:
        def __init__(self, _request: Request, _basetemp: str) -> None:
            self.parallel = True
            self.error = 'collection failed'
            self.reports: List[Dict[str, object]] = []
            self.collection = None
            self.assigned = None
            self.warnings: List[Dict[str, object]] = []
            self.crashed = False
            self.names: Dict[str, str] = {}
            self.finished: List[str] = []
            self.collect_reports: List[Dict[str, object]] = []
            self.nested_errors: List[str] = []
            self.config = None

    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    monkeypatch.setattr('throngtest.worker.Worker', FakeWorker)
    monkeypatch.setattr(pytest, 'main', lambda *_args, **_kwargs: pytest.ExitCode.OK)
    with pytest.raises(SystemExit) as caught:
        worker_main(request.pack())
    assert caught.value.code == pytest.ExitCode.INTERRUPTED


def test_worker_main_reports_collection_payload(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Use the usage-error status and include the mismatching collection."""

    class FakeWorker:
        def __init__(self, _request: Request, _basetemp: str) -> None:
            self.parallel = False
            self.error = ''
            self.reports: List[Dict[str, object]] = []
            self.collection = ['test.py::new']
            self.assigned = None
            self.warnings: List[Dict[str, object]] = []
            self.crashed = False
            self.names: Dict[str, str] = {}
            self.finished: List[str] = []
            self.collect_reports: List[Dict[str, object]] = [
                {'$report_type': 'CollectReport', 'nodeid': 'test.py::new'}
            ]
            self.nested_errors: List[str] = ['node failed']
            self.config = None

    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    monkeypatch.setattr('throngtest.worker.Worker', FakeWorker)
    monkeypatch.setattr(pytest, 'main', lambda *_args, **_kwargs: pytest.ExitCode.OK)
    with pytest.raises(SystemExit) as caught:
        worker_main(request.pack())
    assert caught.value.code == pytest.ExitCode.USAGE_ERROR
    response = read_response(capsys.readouterr().out, request.marker)
    assert response['collection'] == ['test.py::new']
    assert response['collect_reports'] == [
        {'$report_type': 'CollectReport', 'nodeid': 'test.py::new'}
    ]
    assert response['nested_errors'] == ['node failed']


def test_worker_main_maps_empty_assignment_to_ok(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Treat an intentionally empty shard as pytest's successful no-tests run."""

    class FakeWorker:
        def __init__(self, _request: Request, _basetemp: str) -> None:
            self.parallel = False
            self.error = ''
            self.reports: List[Dict[str, object]] = []
            self.collection = None
            self.assigned: List[str] = []
            self.warnings: List[Dict[str, object]] = []
            self.crashed = False
            self.names: Dict[str, str] = {}
            self.finished: List[str] = []
            self.collect_reports: List[Dict[str, object]] = []
            self.nested_errors: List[str] = []
            self.config = None

    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    monkeypatch.setattr('throngtest.worker.Worker', FakeWorker)
    monkeypatch.setattr(
        pytest, 'main', lambda *_args, **_kwargs: pytest.ExitCode.NO_TESTS_COLLECTED
    )
    with pytest.raises(SystemExit) as caught:
        worker_main(request.pack())
    assert caught.value.code == pytest.ExitCode.OK


def test_worker_main_maps_keyboard_interrupt_to_interrupted(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Turn an interrupt raised by pytest.main into an interrupted response."""

    class FakeWorker:
        def __init__(self, _request: Request, _basetemp: str) -> None:
            self.parallel = False
            self.error = ''
            self.reports: List[Dict[str, object]] = []
            self.collection = None
            self.assigned = None
            self.warnings: List[Dict[str, object]] = []
            self.crashed = False
            self.names: Dict[str, str] = {}
            self.finished: List[str] = []
            self.collect_reports: List[Dict[str, object]] = []
            self.nested_errors: List[str] = []
            self.config = None

    request = Request([], None, 1, 'tests', 0, 'marker:', '.')

    def interrupt(*_args: object, **_kwargs: object) -> pytest.ExitCode:
        raise KeyboardInterrupt

    monkeypatch.setattr('throngtest.worker.Worker', FakeWorker)
    monkeypatch.setattr(pytest, 'main', interrupt)
    with pytest.raises(SystemExit) as caught:
        worker_main(request.pack())
    assert caught.value.code == pytest.ExitCode.INTERRUPTED
    response = read_response(capsys.readouterr().out, request.marker)
    assert response['exitcode'] == pytest.ExitCode.INTERRUPTED
    assert 'KeyboardInterrupt' in cast(str, response['error'])


def test_worker_main_keeps_collection_status_with_continue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not replace collection errors with an interrupt when continuation is enabled."""

    class FakeWorker:
        def __init__(self, _request: Request, _basetemp: str) -> None:
            self.parallel = True
            self.error = 'collection failed'
            self.reports: List[Dict[str, object]] = []
            self.collection = None
            self.assigned = None
            self.warnings: List[Dict[str, object]] = []
            self.crashed = False
            self.names: Dict[str, str] = {}
            self.finished: List[str] = []
            self.collect_reports: List[Dict[str, object]] = []
            self.nested_errors: List[str] = []
            self.config = SimpleNamespace(
                getoption=lambda name, **_kwargs: name
                == 'continue_on_collection_errors'
            )

    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    monkeypatch.setattr('throngtest.worker.Worker', FakeWorker)
    monkeypatch.setattr(
        pytest, 'main', lambda *_args, **_kwargs: pytest.ExitCode.TESTS_FAILED
    )
    with pytest.raises(SystemExit) as caught:
        worker_main(request.pack())
    assert caught.value.code == pytest.ExitCode.TESTS_FAILED


def test_worker_main_preserves_failed_reports_with_maxfail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Report a fail-fast interruption as a normal test failure."""

    class FakeWorker:
        def __init__(self, _request: Request, _basetemp: str) -> None:
            self.parallel = True
            self.error = ''
            self.reports: List[Dict[str, object]] = [
                {'nodeid': 'test.py::a', 'outcome': 'failed', 'when': 'call'}
            ]
            self.collection = None
            self.assigned = None
            self.warnings: List[Dict[str, object]] = []
            self.crashed = False
            self.names: Dict[str, str] = {}
            self.finished: List[str] = ['test.py::a']
            self.collect_reports: List[Dict[str, object]] = []
            self.nested_errors: List[str] = []
            self.config = SimpleNamespace(
                getoption=lambda name, **_kwargs: 1 if name == 'maxfail' else False
            )

    request = Request([], None, 1, 'tests', 0, 'marker:', '.')
    monkeypatch.setattr('throngtest.worker.Worker', FakeWorker)
    monkeypatch.setattr(
        pytest, 'main', lambda *_args, **_kwargs: pytest.ExitCode.INTERRUPTED
    )
    with pytest.raises(SystemExit) as caught:
        worker_main(request.pack())
    assert caught.value.code == pytest.ExitCode.TESTS_FAILED
