"""Detailed coverage for transparent isolate-preparation error reporting."""

from itertools import islice
from pathlib import Path
from typing import ClassVar, List, Optional, cast

import pytest
from throng import AbstractManager
from throng.abstracts.results import SimpleRunResult
from throng.errors import (
    CannotInstallDependencyError,
    InfrastructureError,
    InterruptedInstallationError,
    NotSuccessfulRunError,
    PreparationCommandFailedError,
)

from throngtest.protocol import WorkerError
from throngtest.runner import (
    ACQUISITION_PHASE,
    COMMANDS_PHASE,
    MAX_DETAIL_LINES,
    NO_ERROR_MESSAGE,
    PREPARATION_STAGE_ATTRIBUTE,
    PreparationManager,
    backend_error,
    cause_chain,
    class_chain,
    detail_lines,
    exception_detail,
    mark_preparation_stage,
    preparation_activity,
    result_block,
    result_carrier,
    specific_messages,
)
from throngtest.settings import Settings


def make_settings(
    backend: str = 'directories', packages: Optional[List[str]] = None
) -> Settings:
    """Build a minimal Settings object for error-format tests."""
    settings = Settings(_sources=[])
    settings.backend = backend
    if packages is not None:
        settings.packages = packages
    return settings


def install_failure(
    package: str = 'pytest', returncode: int = 1
) -> CannotInstallDependencyError:
    """Create a realistic install failure with PEP 668-like stderr."""
    command = f'python3 -m pip install -- {package}'
    message = f"The installation of package '{package}' failed (command: '{command}')."
    return CannotInstallDependencyError(
        message,
        SimpleRunResult(
            False, returncode, None, 'error: externally-managed-environment'
        ),
    )


class TestPreparationActivity:
    """Verify the stage naming used by the isolate-preparation lead line."""

    def test_install_errors_are_detected(self) -> None:
        """Installation failures report the installing-packages stage."""
        error = install_failure()
        mark_preparation_stage(error)
        assert preparation_activity(error) == 'installing packages'

    def test_wrapped_install_errors_are_detected(self) -> None:
        """Throng's installation wrapper keeps the stage through its cause."""
        inner = install_failure()
        outer = InterruptedInstallationError(str(inner))
        outer.__cause__ = inner
        mark_preparation_stage(outer)
        assert preparation_activity(outer) == 'installing packages'

    def test_preparation_errors_are_detected(self) -> None:
        """Preparation-command failures report their own stage."""
        failure = PreparationCommandFailedError(
            'Failed to execute the isolate preparation commands.'
        )
        mark_preparation_stage(failure)
        assert preparation_activity(failure) == 'running preparation commands'

    def test_tagged_other_errors_report_provisioning(self) -> None:
        """Tagged acquisition errors without a known stage happened while provisioning."""
        failure = RuntimeError('Timed out waiting for a remote isolate.')
        mark_preparation_stage(failure)
        assert preparation_activity(failure) == 'provisioning the isolate'

    def test_commands_phase_errors_report_preparation_commands(self) -> None:
        """Errors escaping while preparation commands run keep that stage name."""
        failure = InfrastructureError('the remote isolate died')
        mark_preparation_stage(failure, COMMANDS_PHASE)
        assert preparation_activity(failure) == 'running preparation commands'

    def test_unknown_phase_has_no_activity(self) -> None:
        """A tag value outside the known phases cannot name a stage."""
        failure = RuntimeError('mystery')
        setattr(failure, PREPARATION_STAGE_ATTRIBUTE, 'something-else')
        assert preparation_activity(failure) is None

    def test_untagged_known_errors_keep_their_stage(self) -> None:
        """Type-based detection works even without the preparation tag."""
        assert preparation_activity(install_failure()) == 'installing packages'
        assert (
            preparation_activity(PreparationCommandFailedError('failed'))
            == 'running preparation commands'
        )

    def test_untagged_unknown_errors_have_no_stage(self) -> None:
        """Unrelated errors keep the generic caller-provided stage."""
        assert preparation_activity(RuntimeError('connection lost')) is None


class TestSpecificMessages:
    """Verify how the report renders the attempted action and the root cause."""

    def test_deepest_cause_wins_without_a_carrier(self) -> None:
        """The bottom of the cause chain describes the failure best."""
        top = RuntimeError('top')
        middle = ValueError('middle')
        bottom = OSError('bottom')
        top.__cause__ = middle
        middle.__cause__ = bottom
        assert specific_messages(top) == ['bottom']

    def test_empty_causes_are_skipped(self) -> None:
        """Blank messages never erase a more specific ancestor."""
        top = RuntimeError('top')
        middle = ValueError('middle')
        empty = RuntimeError('')
        blank = RuntimeError('   ')
        top.__cause__ = middle
        middle.__cause__ = blank
        blank.__cause__ = empty
        assert specific_messages(top) == ['middle']

    def test_single_error_returns_its_message(self) -> None:
        """A cause-less error reports its own message."""
        assert specific_messages(RuntimeError('only')) == ['only']

    def test_all_empty_messages_keep_the_top_message(self) -> None:
        """An entirely empty chain still reports the top-level message."""
        top = RuntimeError('top')
        top.__cause__ = RuntimeError('')
        assert specific_messages(top) == ['top']

    def test_message_less_chain_gets_an_explicit_placeholder(self) -> None:
        """A backend error without any message renders a line, not a blank gap."""
        assert specific_messages(RuntimeError()) == [NO_ERROR_MESSAGE]
        assert specific_messages(InterruptedInstallationError()) == [NO_ERROR_MESSAGE]

    def test_carrier_message_and_differing_root_both_appear(self) -> None:
        """A loss below an installation failure adds its explanation, not replaces it."""
        loss = RuntimeError('the remote isolate died')
        install = CannotInstallDependencyError(
            "The installation of package 'pytest' failed.",
            SimpleRunResult(False, 1),
        )
        install.__cause__ = loss
        top = InterruptedInstallationError(str(install))
        top.__cause__ = install
        assert specific_messages(top) == [
            "The installation of package 'pytest' failed.",
            'the remote isolate died',
        ]

    def test_identical_carrier_and_root_messages_collapse(self) -> None:
        """Throng's wrapper repeats the message; the report shows it once."""
        install = CannotInstallDependencyError('broken', SimpleRunResult(False, 1))
        top = InterruptedInstallationError('broken')
        top.__cause__ = install
        assert specific_messages(top) == ['broken']

    def test_result_carrier_with_empty_message_falls_back(self) -> None:
        """A blank carrier message cannot erase the deeper specific message."""
        deep = RuntimeError('deep reason')
        carrier = CannotInstallDependencyError('', SimpleRunResult(False, 1))
        carrier.__cause__ = deep
        assert specific_messages(carrier) == ['deep reason']


class TestDetailLines:
    """Verify command-output rendering rules."""

    def test_missing_output_is_marked_empty(self) -> None:
        """None and empty streams stay visible instead of looking truncated."""
        assert detail_lines(None) == ['(empty)']
        assert detail_lines('') == ['(empty)']

    def test_short_output_is_kept_as_lines(self) -> None:
        """Ordinary output renders one entry per line."""
        assert detail_lines('first\nsecond') == ['first', 'second']

    def test_output_at_the_limit_is_not_truncated(self) -> None:
        """Exactly MAX_DETAIL_LINES lines stay intact."""
        lines = [f'line {index}' for index in range(MAX_DETAIL_LINES)]
        assert detail_lines('\n'.join(lines)) == lines

    def test_long_output_keeps_head_and_tail(self) -> None:
        """The diagnosis at the end of a long stream must survive truncation."""
        half = MAX_DETAIL_LINES // 2
        lines = [f'line {index}' for index in range(MAX_DETAIL_LINES + 5)]
        rendered = detail_lines('\n'.join(lines))
        assert rendered[:half] == lines[:half]
        assert rendered[half] == '... (5 more lines truncated)'
        assert rendered[half + 1 :] == lines[-half:]
        assert len(rendered) == MAX_DETAIL_LINES + 1

    def test_first_truncatable_line_count_is_exact(self) -> None:
        """One hidden line still triggers head+tail with a singular marker."""
        half = MAX_DETAIL_LINES // 2
        lines = [f'line {index}' for index in range(MAX_DETAIL_LINES + 1)]
        rendered = detail_lines('\n'.join(lines))
        assert rendered[:half] == lines[:half]
        assert rendered[half] == '... (1 more line truncated)'
        assert rendered[half + 1 :] == lines[-half:]

    def test_non_string_output_is_rendered_defensively(self) -> None:
        """A protocol-violating backend cannot crash the report formatter."""
        # The result deliberately violates RunResultProtocol's str typing.
        error = CannotInstallDependencyError(
            'broken',
            SimpleRunResult(False, 1, 42, {'a': 1}),  # type: ignore[arg-type]
        )
        rendered = result_block(error)
        assert 'command stdout:' in rendered
        assert '  42' in rendered
        assert "  {'a': 1}" in rendered

    @pytest.mark.parametrize('value', [0, False, b''])
    def test_falsy_non_string_output_still_renders(self, value: object) -> None:
        """Falsy non-strings render their repr instead of collapsing to (empty)."""
        assert detail_lines(value) == [repr(value)]  # type: ignore[arg-type]

    def test_non_string_output_uses_repr_not_str(self) -> None:
        """repr() survives objects whose __str__ raises; str() would crash."""

        class BrokenStr:
            def __str__(self) -> str:
                raise RuntimeError('broken __str__')

        broken = BrokenStr()
        assert detail_lines(broken) == [repr(broken)]  # type: ignore[arg-type]


class TestResultBlock:
    """Verify the command-result block rendered below the error message."""

    def test_result_renders_exit_code_and_streams(self) -> None:
        """Exit code and both streams appear with labels and indentation."""
        error = CannotInstallDependencyError(
            'broken', SimpleRunResult(False, 17, 'out', 'err')
        )
        assert result_block(error) == [
            'command exit code: 17',
            'command stdout:',
            '  out',
            'command stderr:',
            '  err',
        ]

    def test_result_is_found_on_a_deeper_cause(self) -> None:
        """The result may sit below the reported wrapper error."""
        top = RuntimeError('wrapper')
        top.__cause__ = CannotInstallDependencyError(
            'broken', SimpleRunResult(False, 3, 'o', 'e')
        )
        assert result_block(top)[0] == 'command exit code: 3'

    def test_missing_fields_render_as_empty(self) -> None:
        """Optional streams and exit codes still render instead of disappearing."""
        error = NotSuccessfulRunError('broken', SimpleRunResult(False, None))
        assert result_block(error) == [
            'command exit code: None',
            'command stdout:',
            '  (empty)',
            'command stderr:',
            '  (empty)',
        ]

    def test_errors_without_a_result_render_nothing(self) -> None:
        """Plain exceptions produce no result block."""
        assert result_block(RuntimeError('no result')) == []

    def test_first_result_wins_over_a_deeper_one(self) -> None:
        """One command result per report; the shallowest carrier describes the action."""
        deep = CannotInstallDependencyError(
            'old failure', SimpleRunResult(False, 9, 'x', 'y')
        )
        top = NotSuccessfulRunError(
            'current failure', SimpleRunResult(False, 3, 'a', 'b')
        )
        top.__cause__ = deep
        assert result_block(top) == [
            'command exit code: 3',
            'command stdout:',
            '  a',
            'command stderr:',
            '  b',
        ]


class TestResultCarrier:
    """Verify the shared finder used by the message and the result block."""

    def test_carrier_is_the_first_result_bearing_exception(self) -> None:
        """The walk stops at the shallowest exception carrying a result."""
        carrier = CannotInstallDependencyError('broken', SimpleRunResult(False, 4))
        top = RuntimeError('wrapper')
        top.__cause__ = carrier
        assert result_carrier(top) is carrier

    def test_carrier_is_none_without_results(self) -> None:
        """Chains without command results have no carrier."""
        assert result_carrier(RuntimeError('plain')) is None

    def test_a_result_less_carrier_lets_a_deeper_one_supply_evidence(self) -> None:
        """The walk skips carriers without a result so the deeper evidence renders."""
        inner = CannotInstallDependencyError(
            'inner', SimpleRunResult(False, 8, 'o', 'e')
        )
        outer = CannotInstallDependencyError('outer', None)
        outer.__cause__ = inner
        assert result_carrier(outer) is inner
        assert specific_messages(outer) == ['inner']
        assert result_block(outer) == [
            'command exit code: 8',
            'command stdout:',
            '  o',
            'command stderr:',
            '  e',
        ]


class TestClassChain:
    """Verify the debugging-only trail of exception class names."""

    def test_cause_chain_is_listed(self) -> None:
        """Wrappers and causes appear in top-down order."""
        top = RuntimeError('top')
        top.__cause__ = ValueError('middle')
        assert class_chain(top) == 'RuntimeError -> ValueError'

    def test_group_members_extend_the_trail(self) -> None:
        """ExceptionGroup members contribute their own class names."""

        class GroupError(Exception):
            def __init__(self) -> None:
                super().__init__('group')
                self.exceptions = (RuntimeError('cleanup failed'),)

        assert class_chain(GroupError()) == 'GroupError -> RuntimeError'


class TestExceptionDetail:
    """Verify the user-facing detail block without exception class names."""

    def test_message_and_result_are_rendered(self) -> None:
        """The specific message and command result appear together."""
        error = CannotInstallDependencyError(
            'broken', SimpleRunResult(False, 2, 'out', 'err')
        )
        assert exception_detail(error) == (
            'broken\n'
            'command exit code: 2\n'
            'command stdout:\n'
            '  out\n'
            'command stderr:\n'
            '  err'
        )

    def test_group_members_are_indented_below_the_group(self) -> None:
        """Cleanup groups stay readable under their group message."""

        class GroupError(Exception):
            def __init__(self) -> None:
                super().__init__('group')
                self.exceptions = (
                    RuntimeError('first failed'),
                    CannotInstallDependencyError(
                        'second failed', SimpleRunResult(False, 5, 'o', 'e')
                    ),
                )

        assert exception_detail(GroupError()) == (
            'group\n'
            '  first failed\n'
            '  second failed\n'
            '  command exit code: 5\n'
            '  command stdout:\n'
            '    o\n'
            '  command stderr:\n'
            '    e'
        )

    def test_class_names_never_appear(self) -> None:
        """Exception classes stay out of the user-facing text."""
        error = install_failure()
        detail = exception_detail(error)
        assert 'CannotInstallDependencyError' not in detail
        assert 'externally-managed-environment' in detail


class TestBackendError:
    """Verify the complete final report built by backend_error()."""

    def test_installation_report_is_exact(self) -> None:
        """Pin the whole installation-failure report, including its context line."""
        settings = make_settings(backend='mutacomp', packages=['extra==1'])
        inner = install_failure()
        outer = InterruptedInstallationError(str(inner))
        outer.__cause__ = inner
        mark_preparation_stage(outer)
        message = str(backend_error(outer, 'executing shard', 0, settings))
        assert message == '\n'.join(
            [
                'shard 1 (backend=mutacomp): isolate preparation failed while installing packages',
                '',
                'throngtest installs these packages in each isolate: pytest, throngtest, extra==1',
                '',
                "The installation of package 'pytest' failed (command: 'python3 -m pip install -- pytest').",
                'command exit code: 1',
                'command stdout:',
                '  (empty)',
                'command stderr:',
                '  error: externally-managed-environment',
                '',
                'technical: InterruptedInstallationError -> CannotInstallDependencyError',
            ]
        )

    def test_installation_report_keeps_package_evidence_below_a_loss(self) -> None:
        """A loss wrapped under the install failure adds its explanation without hiding the evidence."""
        settings = make_settings(backend='mutacomp')
        install = install_failure()
        install.__cause__ = RuntimeError('the remote isolate died')
        outer = InterruptedInstallationError(str(install))
        outer.__cause__ = install
        mark_preparation_stage(outer)
        message = str(backend_error(outer, 'executing shard', 0, settings))
        assert (
            'shard 1 (backend=mutacomp): isolate preparation failed while installing packages'
            in message
        )
        assert (
            "The installation of package 'pytest' failed (command: 'python3 -m pip install -- pytest')."
            in message
        )
        assert 'the remote isolate died' in message
        assert 'command exit code: 1' in message
        assert (
            'technical: InterruptedInstallationError -> CannotInstallDependencyError -> RuntimeError'
            in message
        )

    def test_preparation_loss_report_keeps_the_command_and_the_loss(self) -> None:
        """An isolate lost during a preparation command reports both sides of the failure."""
        settings = make_settings(backend='mutacomp')
        lost_result = SimpleRunResult(False, None, None, None)
        inner = NotSuccessfulRunError(
            "Command 'apt-get install -y ffmpeg' terminated prematurely, return code None.",
            lost_result,
        )
        inner.__cause__ = RuntimeError(
            'The API reports that the active isolate failed.'
        )
        outer = PreparationCommandFailedError(
            'Failed to execute the isolate preparation commands.'
        )
        outer.__cause__ = inner
        mark_preparation_stage(outer, COMMANDS_PHASE)
        message = str(backend_error(outer, 'executing shard', 0, settings))
        assert (
            'shard 1 (backend=mutacomp): isolate preparation failed while running preparation commands'
            in message
        )
        assert (
            "Command 'apt-get install -y ffmpeg' terminated prematurely, return code None."
            in message
        )
        assert 'The API reports that the active isolate failed.' in message
        assert 'command exit code: None' in message

    def test_preparation_report_omits_the_package_context(self) -> None:
        """Preparation failures show the failing command, not the package list."""
        settings = make_settings(backend='probe')
        inner = NotSuccessfulRunError(
            "Command 'pip install x' terminated prematurely, return code 7.",
            SimpleRunResult(False, 7, 'out', 'err'),
        )
        outer = PreparationCommandFailedError(
            'Failed to execute the isolate preparation commands.'
        )
        outer.__cause__ = inner
        mark_preparation_stage(outer)
        message = str(backend_error(outer, 'executing shard', 0, settings))
        assert (
            'shard 1 (backend=probe): isolate preparation failed while running preparation commands'
            in message
        )
        assert 'throngtest installs these packages' not in message
        assert (
            "Command 'pip install x' terminated prematurely, return code 7." in message
        )
        assert 'command exit code: 7' in message

    def test_provisioning_report_names_the_backend_error(self) -> None:
        """Tagged backend provisioning failures no longer look like shard errors."""
        settings = make_settings(backend='mutacomp')
        failure = RuntimeError('Timed out waiting for a remote isolate.')
        mark_preparation_stage(failure)
        message = str(backend_error(failure, 'executing shard', 1, settings))
        assert message.startswith(
            'shard 2 (backend=mutacomp): isolate preparation failed while provisioning the isolate'
        )
        assert 'Timed out waiting for a remote isolate.' in message
        assert message.endswith('technical: RuntimeError')

    def test_commands_phase_report_names_preparation_commands(self) -> None:
        """A backend failure tagged while commands run names that stage in the report."""
        settings = make_settings(backend='mutacomp')
        failure = InfrastructureError('the remote isolate died')
        mark_preparation_stage(failure, COMMANDS_PHASE)
        message = str(backend_error(failure, 'executing shard', 0, settings))
        assert (
            'shard 1 (backend=mutacomp): isolate preparation failed while running preparation commands'
            in message
        )
        assert 'the remote isolate died' in message
        assert message.endswith('technical: InfrastructureError')

    def test_report_renders_a_placeholder_for_message_less_errors(self) -> None:
        """A message-less backend error still renders an explicit detail line."""
        settings = make_settings(backend='probe')
        failure = RuntimeError()
        mark_preparation_stage(failure)
        message = str(backend_error(failure, 'executing shard', 0, settings))
        assert (
            'shard 1 (backend=probe): isolate preparation failed while provisioning the isolate'
            in message
        )
        assert '(no error message)' in message
        assert message.endswith('technical: RuntimeError')

    def test_generic_failures_keep_the_caller_stage(self) -> None:
        """Untagged, unrelated errors keep the stage and location they were given."""
        settings = make_settings(backend='probe')
        message = str(
            backend_error(
                RuntimeError('connection lost'), 'releasing pool', None, settings
            )
        )
        assert message.startswith('pool (backend=probe): releasing pool failed')
        assert 'connection lost' in message
        assert message.endswith('technical: RuntimeError')

    def test_worker_exit_codes_are_preserved(self) -> None:
        """A WorkerError keeps its own exit code instead of the default 3."""
        settings = make_settings()
        error = backend_error(
            WorkerError('worker failed', exitcode=5), 'executing shard', 0, settings
        )
        assert error.exitcode == 5

    def test_other_failures_default_to_exit_code_3(self) -> None:
        """Non-worker errors exit with throngtest's internal-error code."""
        settings = make_settings()
        error = backend_error(RuntimeError('failed'), 'executing shard', 0, settings)
        assert error.exitcode == 3

    def test_long_output_is_truncated_inside_the_report(self) -> None:
        """One failing build log cannot flood the terminal with thousands of lines."""
        settings = make_settings()
        long_output = '\n'.join(
            f'line {index}' for index in range(MAX_DETAIL_LINES + 60)
        )
        error = install_failure(returncode=2)
        error.result = SimpleRunResult(False, 2, long_output, None)
        mark_preparation_stage(error)
        message = str(backend_error(error, 'executing shard', 0, settings))
        half = MAX_DETAIL_LINES // 2
        assert f'line {half - 1}' in message
        assert f'line {half}' not in message
        assert f'line {MAX_DETAIL_LINES + 59}' in message
        assert '... (60 more lines truncated)' in message

    def test_the_technical_trail_covers_grouped_failures(self) -> None:
        """Cleanup groups keep every member class reachable for debugging."""

        class GroupError(Exception):
            def __init__(self) -> None:
                super().__init__('cleanup group')
                self.exceptions = (RuntimeError('cleanup failed'),)

        settings = make_settings()
        message = str(backend_error(GroupError(), 'releasing pool', None, settings))
        assert 'technical: GroupError -> RuntimeError' in message
        assert message.count('GroupError') == 1


class FakeIsolate:
    """A minimal isolate returning scripted command results."""

    def __init__(self, result: SimpleRunResult) -> None:
        self.result = result
        self.killed = False

    def run(self, instruction, token=None, exception=False):  # noqa: ARG002
        if exception is True and not self.result.success:
            raise NotSuccessfulRunError(
                f'Command {instruction!r} terminated prematurely, return code {self.result.returncode}.',
                self.result,
            )
        return self.result

    def kill(self) -> None:
        self.killed = True


class FakeManager:
    """A minimal manager whose isolate acquisition behavior is scripted."""

    path: ClassVar[Path] = Path()
    exclude: ClassVar[List[str]] = []
    packages: ClassVar[List[str]] = []

    def __init__(
        self, isolate: FakeIsolate, acquisition_error: Optional[BaseException] = None
    ) -> None:
        self.isolate = isolate
        self.acquisition_error = acquisition_error

    def get(self, _state, token=None):  # noqa: ARG002
        if self.acquisition_error is not None:
            raise self.acquisition_error
        return self.isolate

    def read(self) -> bytes:
        return b'state'


class TestPreparationManagerTagging:
    """Every failure before the first shard command must be tagged for stage naming."""

    def test_provisioning_failures_are_tagged(self) -> None:
        """Backend acquisition errors become provisioning-stage reports."""
        manager = FakeManager(
            FakeIsolate(SimpleRunResult(True, 0)), RuntimeError('remote offline')
        )
        wrapper = PreparationManager(cast(AbstractManager, manager), [])
        with pytest.raises(RuntimeError) as caught:
            wrapper.get(b'state')
        assert (
            getattr(caught.value, PREPARATION_STAGE_ATTRIBUTE, None)
            == ACQUISITION_PHASE
        )
        assert preparation_activity(caught.value) == 'provisioning the isolate'

    def test_installation_failures_are_tagged(self) -> None:
        """Backend installation errors keep the installing-packages stage."""
        failure = InterruptedInstallationError('installation failed')
        manager = FakeManager(FakeIsolate(SimpleRunResult(True, 0)), failure)
        wrapper = PreparationManager(cast(AbstractManager, manager), [])
        with pytest.raises(InterruptedInstallationError) as caught:
            wrapper.get(b'state')
        assert (
            getattr(caught.value, PREPARATION_STAGE_ATTRIBUTE, None)
            == ACQUISITION_PHASE
        )
        assert preparation_activity(caught.value) == 'installing packages'

    def test_preparation_command_failures_are_tagged(self) -> None:
        """A failing preparation command reports the preparation stage."""
        manager = FakeManager(FakeIsolate(SimpleRunResult(False, 7, 'out', 'err')))
        wrapper = PreparationManager(cast(AbstractManager, manager), ['pip install x'])
        with pytest.raises(PreparationCommandFailedError) as caught:
            wrapper.get(b'state')
        assert preparation_activity(caught.value) == 'running preparation commands'
        assert isinstance(caught.value.__cause__, NotSuccessfulRunError)
        assert manager.isolate.killed

    def test_preparation_loop_failures_carry_the_commands_phase(self) -> None:
        """A backend failure while commands run keeps the commands stage name."""

        class DyingIsolate(FakeIsolate):
            def run(self, instruction, token=None, exception=False):  # noqa: ARG002
                raise InfrastructureError('the remote isolate died')

        manager = FakeManager(DyingIsolate(SimpleRunResult(True, 0)))
        wrapper = PreparationManager(cast(AbstractManager, manager), ['prepare'])
        with pytest.raises(InfrastructureError) as caught:
            wrapper.get(b'state')
        assert (
            getattr(caught.value, PREPARATION_STAGE_ATTRIBUTE, None) == COMMANDS_PHASE
        )
        assert preparation_activity(caught.value) == 'running preparation commands'
        assert manager.isolate.killed

    def test_kill_failure_does_not_mask_a_backend_error(self) -> None:
        """A cleanup error must not replace the real failure or its stage."""

        class UntidyIsolate(FakeIsolate):
            def run(self, instruction, token=None, exception=False):  # noqa: ARG002
                raise InfrastructureError('the remote isolate died')

            def kill(self) -> None:
                raise RuntimeError('cleanup exploded')

        manager = FakeManager(UntidyIsolate(SimpleRunResult(True, 0)))
        wrapper = PreparationManager(cast(AbstractManager, manager), ['prepare'])
        with pytest.raises(InfrastructureError) as caught:
            wrapper.get(b'state')
        assert preparation_activity(caught.value) == 'running preparation commands'

    def test_kill_failure_does_not_mask_a_failed_command(self) -> None:
        """The preparation failure surfaces even when isolate cleanup explodes."""

        class UntidyIsolate(FakeIsolate):
            def kill(self) -> None:
                raise RuntimeError('cleanup exploded')

        manager = FakeManager(UntidyIsolate(SimpleRunResult(False, 7, 'out', 'err')))
        wrapper = PreparationManager(cast(AbstractManager, manager), ['prepare'])
        with pytest.raises(PreparationCommandFailedError) as caught:
            wrapper.get(b'state')
        assert preparation_activity(caught.value) == 'running preparation commands'

    def test_permissive_success_flag_reports_the_command(self) -> None:
        """Backends returning success with a nonzero code still name the command."""
        manager = FakeManager(FakeIsolate(SimpleRunResult(True, 7, 'out', 'err')))
        wrapper = PreparationManager(cast(AbstractManager, manager), ['pip install x'])
        with pytest.raises(PreparationCommandFailedError) as caught:
            wrapper.get(b'state')
        cause = caught.value.__cause__
        assert isinstance(cause, NotSuccessfulRunError)
        assert str(cause) == (
            "The preparation command 'pip install x' returned a nonzero or missing exit code."
        )
        assert cause.result is not None
        assert cause.result.returncode == 7

    def test_successful_preparation_stays_untouched(self) -> None:
        """A prepared isolate passes through without any tagging side effects."""
        isolate = FakeIsolate(SimpleRunResult(True, 0))
        manager = FakeManager(isolate)
        wrapper = PreparationManager(cast(AbstractManager, manager), [])
        assert wrapper.get(b'state') is isolate


def test_cyclic_causes_terminate_everywhere() -> None:
    """Accidental cause cycles must not hang or crash the report formatter."""
    first = RuntimeError('first')
    second = ValueError('second')
    first.__cause__ = second
    second.__cause__ = first
    # Bounded consumption fails fast instead of hanging if the cycle guard goes.
    assert len(list(islice(cause_chain(first), 10))) == 2
    assert preparation_activity(first) is None
    assert result_carrier(first) is None
    assert specific_messages(first) == ['second']
    message = str(backend_error(first, 'executing shard', 0, make_settings()))
    assert 'technical: RuntimeError -> ValueError' in message


def test_provisioning_failure_reports_the_preparation_stage_end_to_end(
    pytester: pytest.Pytester,
) -> None:
    """A backend that cannot provision the isolate names that stage in pytest's exit."""
    pytester.makeconftest(
        """
        from typing import List, Optional, Union

        from pathlib import Path

        from throng import AbstractManager, throng

        class OfflineManager(AbstractManager):
            def _get(self, state: bytes, token=None):
                raise RuntimeError('Timed out waiting for a remote isolate.')

            def read(self) -> bytes:
                return b'state'

        @throng.plugin(unique=True)
        def probe(path: Union[str, Path] = '.', exclude: Optional[List[str]] = None,
                  prepare: Optional[List[str]] = None, packages: Optional[List[str]] = None) -> OfflineManager:
            return OfflineManager(path, exclude, prepare, packages)
        """
    )
    pytester.makepyfile('def test_never(): assert False')
    result = pytester.runpytest_subprocess(
        '--isolates=1', '--backend=probe', timeout=30
    )
    assert result.ret == pytest.ExitCode.INTERNAL_ERROR
    output = result.stdout.str() + result.stderr.str()
    assert (
        'shard 1 (backend=probe): isolate preparation failed while provisioning the isolate'
        in output
    )
    assert 'Timed out waiting for a remote isolate.' in output
    assert 'technical: RuntimeError' in output
    assert 'executing shard' not in output
