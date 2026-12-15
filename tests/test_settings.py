import json
import sys
from types import SimpleNamespace
from typing import cast

import pytest

from throngtest import plugin
from throngtest.protocol import Request
from throngtest.settings import ARGUMENTS, WORKER, Settings, read_settings


def test_defaults(pytester: pytest.Pytester) -> None:
    """Use the documented defaults when no configuration source supplies values."""
    settings = read_settings(pytester.parseconfig())
    assert settings.isolates == 4
    assert settings.tests_per_shard == 0
    assert settings.check_fingerprints is False
    assert settings.backend == 'directories'
    assert settings.distribution == 'tests'
    assert settings.python == sys.executable
    assert '.git/' in settings.exclude
    assert settings.preparation == []
    assert settings.packages == []


def test_precedence_and_fresh_environment(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolve CLI over environment over TOML and reread changing environment values.

    Reusing the same pytest config after environment changes detects settings
    cached between reads; explicit CLI values then verify the highest priority.
    """
    pytester.makepyprojecttoml(
        '[tool.throngtest]\nisolates = 2\ntests_per_shard = 5\nbackend = "local"\ndistribution = "files"\nexclude = ["large/"]'
    )
    config = pytester.parseconfig()
    assert read_settings(config).isolates == 2
    assert read_settings(config).tests_per_shard == 5
    assert read_settings(config).backend == 'local'
    assert read_settings(config).distribution == 'files'
    assert read_settings(config).exclude == ['large/']
    monkeypatch.setenv('THRONGTEST_ISOLATES', '3')
    assert read_settings(config).isolates == 3
    monkeypatch.setenv('THRONGTEST_ISOLATES', '4')
    assert read_settings(config).isolates == 4
    monkeypatch.setenv('THRONGTEST_TESTS_PER_SHARD', '6')
    assert read_settings(config).tests_per_shard == 6
    config = pytester.parseconfig(
        '--isolates=0',
        '--tests-per-shard=7',
        '--distribution=tests',
        '--python=custom python',
        '--exclude=["custom/"]',
    )
    settings = read_settings(config)
    assert settings.isolates == 0
    assert settings.tests_per_shard == 7
    assert settings.distribution == 'tests'
    assert settings.python == 'custom python'
    assert settings.exclude == ['custom/']


@pytest.mark.parametrize(
    ('name', 'value'),
    [
        ('isolates', '-1'),
        ('isolates', 'nope'),
        ('tests-per-shard', '-1'),
        ('tests-per-shard', 'nope'),
        ('backend', ' '),
        ('distribution', 'other'),
        ('python', ''),
        ('exclude', 'oops'),
        ('preparation', 'oops'),
        ('packages', 'oops'),
    ],
)
def test_invalid_cli(pytester: pytest.Pytester, name: str, value: str) -> None:
    """Report invalid CLI values as plugin-specific pytest usage errors."""
    with pytest.raises(pytest.UsageError, match='throngtest:'):
        read_settings(pytester.parseconfig(f'--{name}={value}'))


def test_isolates_cli(pytester: pytest.Pytester) -> None:
    """Advertise --isolates and reject removed shard-count options."""
    result = pytester.runpytest_subprocess('--help')
    assert result.ret == pytest.ExitCode.OK
    assert '--isolates=COUNT' in result.stdout.str()
    assert '--tests-per-shard=COUNT' in result.stdout.str()
    assert '--commands' not in result.stdout.str()
    assert '--throngtest-workers' not in result.stdout.str()
    with pytest.raises(
        pytest.UsageError, match='unrecognized arguments: --throngtest-workers=2'
    ):
        pytester.parseconfig('--throngtest-workers=2')
    with pytest.raises(pytest.UsageError, match='unrecognized arguments: --commands=2'):
        pytester.parseconfig('--commands=2')


@pytest.mark.parametrize(
    'name',
    [
        'backend',
        'distribution',
        'python',
        'exclude',
        'preparation',
        'packages',
        'tests-per-shard',
        'check-fingerprints',
        'no-check-fingerprints',
    ],
)
def test_unprefixed_options_replace_old_names(
    pytester: pytest.Pytester, name: str
) -> None:
    """Expose the shorter CLI spelling and reject the removed prefixed name."""
    result = pytester.runpytest_subprocess('--help')
    assert result.ret == pytest.ExitCode.OK
    option = (
        f'--{name}'
        if name.endswith('check-fingerprints')
        else f'--{name}={"COUNT" if name == "tests-per-shard" else name.upper()}'
    )
    assert option in result.stdout.str()
    assert f'--throngtest-{name}' not in result.stdout.str()
    with pytest.raises(
        pytest.UsageError, match='unrecognized arguments: --throngtest-'
    ):
        pytester.parseconfig(f'--throngtest-{name}')


def test_plugin_cmdline_main_suspends_outer_xdist(pytester: pytest.Pytester) -> None:
    """Suspend xdist's outer runner before the controller collects tests."""
    config = pytester.parseconfig('--isolates=1', '-n2')
    generator = plugin.pytest_cmdline_main(config)
    next(generator)
    with pytest.raises(StopIteration):
        generator.send(None)
    assert config.option.numprocesses == 0


@pytest.mark.parametrize('option', ['--setup-plan', '--setup-only'])
def test_plugin_setup_modes_skip_distribution(
    pytester: pytest.Pytester, option: str
) -> None:
    """Leave setup planning modes to the controller instead of registering Runner."""
    config = pytester.parseconfig('--isolates=1', option)
    plugin.pytest_configure(config)
    assert not config.pluginmanager.hasplugin('throngtest-runner')


def test_plugin_loads_initial_arguments_and_worker_shard(
    pytester: pytest.Pytester,
) -> None:
    """Store initial arguments and register a shard when worker input is present."""
    early = SimpleNamespace(stash={})
    plugin.pytest_load_initial_conftests(cast(pytest.Config, early), ['-x', 'test.py'])
    assert early.stash[ARGUMENTS] == ['-x', 'test.py']
    config = pytester.parseconfig('--isolates=1')
    config.workerinput = {  # type: ignore[attr-defined]
        'throngtest': Request([], None, 1, 'tests', 0, 'marker:', '.').pack()
    }
    plugin.pytest_configure(config)
    assert config.stash[WORKER] is True
    assert config.pluginmanager.hasplugin('throngtest-shard')


@pytest.mark.parametrize('option', ['--pdb', '--lf'])
def test_plugin_rejects_incompatible_options(
    pytester: pytest.Pytester, option: str
) -> None:
    """Reject debugging and cache-dependent options during plugin configuration."""
    config = pytester.parseconfig('--isolates=1', option)
    with pytest.raises(pytest.UsageError):
        plugin.pytest_configure(config)


@pytest.mark.parametrize(
    'setting',
    [
        'isolates = "two"',
        'isolates = true',
        'tests_per_shard = "two"',
        'tests_per_shard = true',
        'tests_per_shard = -1',
    ],
)
def test_invalid_toml_value(pytester: pytest.Pytester, setting: str) -> None:
    """Reject TOML counts whose type or value is invalid."""
    pytester.makepyprojecttoml(f'[tool.throngtest]\n{setting}')
    with pytest.raises(pytest.UsageError, match='throngtest:'):
        read_settings(pytester.parseconfig())


@pytest.mark.parametrize('value', ['-1', 'nope'])
def test_invalid_tests_per_shard_environment(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """Reject invalid shard targets from the environment source too."""
    monkeypatch.setenv('THRONGTEST_TESTS_PER_SHARD', value)
    with pytest.raises(pytest.UsageError, match='throngtest:'):
        read_settings(pytester.parseconfig())


@pytest.mark.skipif(
    sys.platform == 'win32', reason='Windows environment variables are case-insensitive'
)
def test_case_colliding_environment_is_rejected(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Report ambiguous case-insensitive environment names as a usage error."""
    monkeypatch.setenv('THRONGTEST_TESTS_PER_SHARD', '3')
    monkeypatch.setenv('Throngtest_Tests_Per_Shard', '4')
    with pytest.raises(pytest.UsageError, match='capitalized'):
        read_settings(pytester.parseconfig())


@pytest.mark.parametrize('source', ['environment', 'mixed-case-environment', 'toml'])
def test_removed_commands_setting_is_rejected(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, source: str
) -> None:
    """Fail loudly instead of silently ignoring the replaced setting."""
    if source == 'environment':
        monkeypatch.setenv('THRONGTEST_COMMANDS', '3')
    elif source == 'mixed-case-environment':
        monkeypatch.setenv('Throngtest_Commands', '3')
    else:
        pytester.makepyprojecttoml('[tool.throngtest]\ncommands = 3')
    with pytest.raises(pytest.UsageError, match=r'commands.*tests_per_shard'):
        read_settings(pytester.parseconfig())


@pytest.mark.parametrize('value', ['"commands"', '5', '[]'])
def test_invalid_throngtest_table(pytester: pytest.Pytester, value: str) -> None:
    """Reject a non-table configuration before inspecting its keys."""
    pytester.makepyprojecttoml('[tool]\nthrongtest = ' + value)
    with pytest.raises(
        pytest.UsageError, match=r'\[tool\.throngtest\] must be a table'
    ):
        read_settings(pytester.parseconfig())


@pytest.mark.parametrize('name', ['preparation', 'packages'])
def test_list_precedence_and_empty_override(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    """Replace lists by source priority, reread the environment, and allow empty overrides."""
    pytester.makepyprojecttoml(f'[tool.throngtest]\n{name} = ["first", "second"]')
    config = pytester.parseconfig()
    assert getattr(read_settings(config), name) == ['first', 'second']
    monkeypatch.setenv('THRONGTEST_' + name.upper(), '["environment"]')
    assert getattr(read_settings(config), name) == ['environment']
    monkeypatch.setenv('THRONGTEST_' + name.upper(), '["changed"]')
    assert getattr(read_settings(config), name) == ['changed']
    for arguments in ([f'--{name}=["CLI"]'], [f'--{name}', '["CLI"]']):
        assert getattr(read_settings(pytester.parseconfig(*arguments)), name) == ['CLI']
    assert getattr(read_settings(pytester.parseconfig(f'--{name}=[]')), name) == []
    monkeypatch.setenv('THRONGTEST_' + name.upper(), '[]')
    assert getattr(read_settings(pytester.parseconfig()), name) == []


@pytest.mark.parametrize('name', ['preparation', 'packages'])
@pytest.mark.parametrize('source', ['cli', 'environment', 'toml'])
@pytest.mark.parametrize(
    'value', ['not a list', [42], [True], [''], [' \t'], [['nested']]]
)
def test_invalid_lists(
    pytester: pytest.Pytester,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    source: str,
    value: object,
) -> None:
    """Reject malformed lists and blank entries from every settings source."""
    encoded = json.dumps(value)
    arguments = []
    if source == 'cli':
        arguments = [f'--{name}=' + encoded]
    elif source == 'environment':
        monkeypatch.setenv('THRONGTEST_' + name.upper(), encoded)
    else:
        pytester.makepyprojecttoml(f'[tool.throngtest]\n{name} = ' + encoded)
    with pytest.raises(pytest.UsageError, match='throngtest:'):
        read_settings(pytester.parseconfig(*arguments))


def test_package_defaults_are_independent() -> None:
    """Mutating one session's package list must not affect later sessions."""
    settings = Settings(_sources=[])
    settings.packages.append('example==1.0')
    assert Settings(_sources=[]).packages == []


def test_package_specifications_are_preserved(pytester: pytest.Pytester) -> None:
    """Leave requirements, extras, URLs, quoting, and installer flags to the backend."""
    packages = [
        'example[extra]>=1.2,<2',
        'example @ https://example.org/package.whl',
        '"local wheel.whl"',
        '-r requirements.txt',
    ]
    assert (
        read_settings(
            pytester.parseconfig('--packages=' + json.dumps(packages))
        ).packages
        == packages
    )


def test_fingerprint_flag_precedence(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Resolve fingerprint booleans by source priority and the last explicit CLI flag."""
    pytester.makepyprojecttoml('[tool.throngtest]\ncheck_fingerprints = true')
    config = pytester.parseconfig()
    assert read_settings(config).check_fingerprints is True
    monkeypatch.setenv('THRONGTEST_CHECK_FINGERPRINTS', 'false')
    assert read_settings(config).check_fingerprints is False
    assert (
        read_settings(pytester.parseconfig('--check-fingerprints')).check_fingerprints
        is True
    )
    monkeypatch.setenv('THRONGTEST_CHECK_FINGERPRINTS', 'true')
    assert read_settings(config).check_fingerprints is True
    assert (
        read_settings(
            pytester.parseconfig('--no-check-fingerprints')
        ).check_fingerprints
        is False
    )
    assert (
        read_settings(
            pytester.parseconfig('--check-fingerprints', '--no-check-fingerprints')
        ).check_fingerprints
        is False
    )
    assert (
        read_settings(
            pytester.parseconfig('--no-check-fingerprints', '--check-fingerprints')
        ).check_fingerprints
        is True
    )


@pytest.mark.parametrize(
    ('source', 'value'),
    [
        ('environment', 'maybe'),
        ('environment', '[]'),
        ('toml', '1'),
        ('toml', '"true"'),
        ('toml', '[]'),
    ],
)
def test_invalid_fingerprint_boolean(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, source: str, value: str
) -> None:
    """Reject invalid environment booleans and nonboolean TOML fingerprint settings."""
    if source == 'environment':
        monkeypatch.setenv('THRONGTEST_CHECK_FINGERPRINTS', value)
    else:
        pytester.makepyprojecttoml('[tool.throngtest]\ncheck_fingerprints = ' + value)
    with pytest.raises(pytest.UsageError, match='throngtest:'):
        read_settings(pytester.parseconfig())
