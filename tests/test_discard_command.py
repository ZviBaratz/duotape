"""``duotape discard``: it asks first, names the recording it asked about, and says how the discard ended."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from duotape.cli import (
    BUSY_MESSAGE,
    INTERRUPTED_EXIT_CODE,
    USAGE_EXIT_CODE,
    CliDependencies,
    ask_on_terminal,
    build_parser,
    interruption_message,
    main,
)
from duotape.config import Settings
from duotape.discard import DISCARDING_ANSWER, NOT_THAT_RECORDING_ANSWER, TOO_LATE_ANSWER
from duotape.runtime_paths import RuntimePaths
from duotape.session_control import SessionControlError
from duotape.session_state import SessionPhase, SessionStatus, write_status
from duotape.systemd_units import ManagerStopState

STARTED_AT = "2026-12-02T09:36:00"
FOLDER = "/recordings/2026-12-02_0936_standup"
INVOCATION_ID = "0123456789abcdef0123456789abcdef"
OTHER_INVOCATION_ID = "fedcba9876543210fedcba9876543210"
RECORDING_STATE = "active"


class FakeDiscardSystem:
    """The unit, the terminal and the supervisor's answers that ``duotape discard`` touches."""

    def __init__(self, paths: RuntimePaths, *, unit_state: str = RECORDING_STATE, is_interactive: bool = True) -> None:
        self.paths = paths
        self.unit_state = unit_state
        self.is_interactive = is_interactive
        self.typed_answers: list[str] = []
        self.ask_error: BaseException | None = None
        self.prompts: list[str] = []
        self.current_invocation_id: str | None = INVOCATION_ID
        self.requested_ids: list[str] = []
        self.answer = DISCARDING_ANSWER
        self.request_error: SessionControlError | None = None
        self.status_after_the_wait: SessionStatus | None = None
        self.invocation_id_error: BaseException | None = None
        self.request_interrupt: BaseException | None = None
        self.unit_stays_up = False
        self.unit_state_sequence: list[str] = []
        self.sleeps_until_interrupted = False

    def dependencies(self) -> CliDependencies:
        return CliDependencies(
            paths=self.paths,
            load_settings=lambda: Settings(),
            unit_state=self.read_unit_state,
            start_unit=lambda *_arguments, **_options: None,
            stop_unit=lambda *_arguments, **_options: None,
            notify=lambda *_arguments, **_options: None,
            wall_clock=lambda: datetime_to_seconds("2026-12-02T09:48:34"),
            find_launcher=lambda: Path("/opt/duotape/bin/duotape"),
            environment={},
            close_leftover_obs=lambda: True,
            serve_buttons=lambda _notice, _buttons: True,
            is_interactive=lambda: self.is_interactive,
            ask=self.ask,
            unit_invocation_id=self.read_invocation_id,
            request_discard=self.request_discard,
            notify_replacing=lambda *_arguments, **_options: None,
            tray_introduced_marker_file=self.paths.root / "tray-introduced",
            read_tray_host_presence=lambda: True,
            is_call_running=lambda _settings: False,
            read_manager_stop_state=lambda: ManagerStopState.CANNOT_TELL,
            sleep=self.sleep,
        )

    def read_invocation_id(self, _unit: str) -> str | None:
        if self.invocation_id_error is not None:
            raise self.invocation_id_error
        return self.current_invocation_id

    def sleep(self, _seconds: float) -> None:
        if self.sleeps_until_interrupted:
            raise KeyboardInterrupt

    def read_unit_state(self, _unit: str) -> str:
        if self.unit_state_sequence:
            self.unit_state = self.unit_state_sequence.pop(0)
        return self.unit_state

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if self.ask_error is not None:
            raise self.ask_error
        return self.typed_answers.pop(0) if self.typed_answers else ""

    def request_discard(self, invocation_id: str) -> str:
        self.requested_ids.append(invocation_id)
        if self.request_interrupt is not None:
            raise self.request_interrupt
        if self.request_error is not None:
            raise self.request_error
        # The supervisor discards, and the unit has stopped by the time the command stops waiting.
        if not self.unit_stays_up:
            self.unit_state = "inactive"
        if self.status_after_the_wait is not None:
            write_status(self.paths.status_file, self.status_after_the_wait)
        return self.answer


def datetime_to_seconds(timestamp: str) -> float:
    from datetime import datetime

    return datetime.fromisoformat(timestamp).timestamp()


def recording_status(
    phase: SessionPhase = SessionPhase.RECORDING,
    warnings: list[str] | None = None,
    *,
    is_discard_requested: bool = False,
) -> SessionStatus:
    return SessionStatus(
        phase, "audio", STARTED_AT, FOLDER, warnings=warnings or [], is_discard_requested=is_discard_requested
    )


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    runtime_paths = RuntimePaths(tmp_path)
    runtime_paths.obs_dir.mkdir(parents=True)
    return runtime_paths


@pytest.fixture
def system(paths: RuntimePaths) -> FakeDiscardSystem:
    write_status(paths.status_file, recording_status())
    return FakeDiscardSystem(paths)


def run_discard(system: FakeDiscardSystem, *options: str) -> int:
    return main(["discard", *options], system.dependencies())


def test_discard_with_nothing_recording_says_so(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeDiscardSystem(paths, unit_state="inactive")
    assert run_discard(system) == 1
    assert "duotape: not recording" in capsys.readouterr().err
    assert system.prompts == []
    assert system.requested_ids == []


def test_discard_while_saving_is_too_late(system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]) -> None:
    system.unit_state = "deactivating"
    assert run_discard(system) == 1
    assert f"duotape: too late: it is being saved to {FOLDER}" in capsys.readouterr().err
    assert system.prompts == []
    assert system.requested_ids == []


def test_discard_without_a_terminal_or_yes_refuses(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.is_interactive = False
    assert run_discard(system) == USAGE_EXIT_CODE
    assert "duotape: discard asks first; run it in a terminal, or pass --yes" in capsys.readouterr().err
    assert system.requested_ids == []


@pytest.mark.parametrize("typed_answer", ["", "n", "no", "Y?", "maybe", "yes please"])
def test_discard_keeps_the_recording_unless_the_answer_is_yes(
    system: FakeDiscardSystem, typed_answer: str, capsys: pytest.CaptureFixture[str]
) -> None:
    system.typed_answers = [typed_answer]
    assert run_discard(system) == 1
    assert "duotape: not discarded" in capsys.readouterr().err
    assert system.requested_ids == []


@pytest.mark.parametrize("typed_answer", ["y", "yes", "Y", " YES \n"])
def test_discard_goes_ahead_on_a_yes(system: FakeDiscardSystem, typed_answer: str) -> None:
    system.typed_answers = [typed_answer]
    system.status_after_the_wait = recording_status(SessionPhase.CANCELLED)
    assert run_discard(system) == 0
    assert system.requested_ids == [INVOCATION_ID]


def test_discard_asks_with_the_folder_the_time_and_how_long_it_has_run(system: FakeDiscardSystem) -> None:
    run_discard(system)
    assert system.prompts == [
        "Discard the recording in 2026-12-02_0936_standup (since 09:36, 12:34 so far)? This cannot be undone. [y/N] "
    ]


def test_discard_with_yes_asks_nothing(system: FakeDiscardSystem) -> None:
    system.is_interactive = False
    system.status_after_the_wait = recording_status(SessionPhase.CANCELLED)
    assert run_discard(system, "--yes") == 0
    assert system.prompts == []
    assert system.requested_ids == [INVOCATION_ID]


def test_discard_passes_the_invocation_it_asked_about(system: FakeDiscardSystem) -> None:
    system.typed_answers = ["y"]
    system.status_after_the_wait = recording_status(SessionPhase.CANCELLED)

    original_ask = system.ask

    def ask_while_a_new_recording_begins(prompt: str) -> str:
        # The recording asked about ends and another begins while the person thinks.
        system.current_invocation_id = OTHER_INVOCATION_ID
        return original_ask(prompt)

    dependencies = system.dependencies()
    dependencies.ask = ask_while_a_new_recording_begins
    assert main(["discard"], dependencies) == 0
    assert system.requested_ids == [INVOCATION_ID]


def test_discard_asks_about_the_recording_whose_invocation_it_sends(
    system: FakeDiscardSystem, paths: RuntimePaths
) -> None:
    # A recording ends and another begins just as the command looks. The ID is read before the status, so the question
    # names the recording the ID is of (or a later one, which the supervisor refuses): never an earlier one, which
    # would send the new recording's ID with the old recording's name.
    system.typed_answers = ["y"]
    system.status_after_the_wait = recording_status(SessionPhase.CANCELLED)
    new_recording_status = SessionStatus(
        SessionPhase.RECORDING, "audio", "2026-12-02T09:48:00", "/recordings/2026-12-02_0948_retro"
    )
    original_read_invocation_id = system.read_invocation_id

    def read_the_invocation_id_as_a_new_recording_begins(unit: str) -> str | None:
        write_status(paths.status_file, new_recording_status)
        system.current_invocation_id = OTHER_INVOCATION_ID
        return original_read_invocation_id(unit)

    dependencies = system.dependencies()
    dependencies.unit_invocation_id = read_the_invocation_id_as_a_new_recording_begins
    main(["discard"], dependencies)
    assert system.requested_ids == [OTHER_INVOCATION_ID]
    assert system.prompts[0].startswith("Discard the recording in 2026-12-02_0948_retro ")


def test_discard_reports_a_clean_discard(system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]) -> None:
    system.typed_answers = ["y"]
    system.status_after_the_wait = recording_status(SessionPhase.CANCELLED)
    assert run_discard(system) == 0
    assert "duotape: discarded; nothing was saved" in capsys.readouterr().out


def test_discard_reports_what_was_left(system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]) -> None:
    system.typed_answers = ["y"]
    items_left = ["Could not delete /r/x/audio.mka: permission denied.", "Your other files in /r/x were kept."]
    system.status_after_the_wait = recording_status(SessionPhase.CANCELLED, warnings=items_left)
    assert run_discard(system) == 1
    output = capsys.readouterr()
    assert f"duotape: discarded, with problems: {' '.join(items_left)}" in output.err


def test_discard_says_when_the_recording_has_ended(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.typed_answers = ["y"]
    system.answer = NOT_THAT_RECORDING_ANSWER
    assert run_discard(system) == 1
    assert "duotape: not discarded: the recording you were asked about has ended" in capsys.readouterr().err


def test_discard_says_when_it_is_too_late(system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]) -> None:
    system.typed_answers = ["y"]
    system.answer = TOO_LATE_ANSWER
    assert run_discard(system) == 1
    assert f"duotape: too late: it is being saved to {FOLDER}" in capsys.readouterr().err


def test_discard_before_the_supervisor_answers_says_try_again(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.typed_answers = ["y"]
    system.request_error = SessionControlError("no supervisor")
    assert run_discard(system) == 1
    assert f"duotape: {BUSY_MESSAGE}" in capsys.readouterr().err


def test_ctrl_c_at_the_question_discards_nothing(system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]) -> None:
    system.ask_error = KeyboardInterrupt()
    assert run_discard(system) == INTERRUPTED_EXIT_CODE
    assert "duotape: not discarded" in capsys.readouterr().err
    assert system.requested_ids == []


def test_ctrl_c_before_the_request_is_sent_says_not_discarded(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.invocation_id_error = KeyboardInterrupt()
    assert run_discard(system, "--yes") == INTERRUPTED_EXIT_CODE
    assert "duotape: not discarded" in capsys.readouterr().err
    assert system.requested_ids == []


def test_ctrl_c_during_the_call_claims_neither_outcome(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.request_interrupt = KeyboardInterrupt()
    assert run_discard(system, "--yes") == INTERRUPTED_EXIT_CODE
    error_output = capsys.readouterr().err
    assert "duotape: interrupted; see 'duotape status'" in error_output
    assert "not discarded" not in error_output
    assert "being discarded" not in error_output


def test_the_interruption_message_of_discard_claims_neither_outcome() -> None:
    arguments = build_parser().parse_args(["discard"])
    assert interruption_message(arguments) == "interrupted; see 'duotape status'"


def test_ctrl_c_during_the_wait_says_the_discard_goes_on(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.unit_stays_up = True
    system.sleeps_until_interrupted = True
    assert run_discard(system, "--yes") == INTERRUPTED_EXIT_CODE
    assert "stopped waiting; the recording is still being discarded" in capsys.readouterr().err


def test_a_discard_already_under_way_is_waited_for_not_called_too_late(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    # The unit is stopping when the command looks, and has stopped by its first poll.
    system.unit_state_sequence = ["deactivating", "deactivating", "inactive"]
    write_status(system.paths.status_file, recording_status(SessionPhase.CANCELLED, is_discard_requested=True))
    assert run_discard(system) == 0
    output = capsys.readouterr()
    assert "duotape: discarded; nothing was saved" in output.out
    assert "too late" not in output.err
    assert system.prompts == []
    assert system.requested_ids == []


def test_a_call_that_timed_out_is_not_a_try_again(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.request_error = SessionControlError("timeout", is_supervisor_missing=False)
    assert run_discard(system, "--yes") == 1
    error_output = capsys.readouterr().err
    assert "duotape: no answer from the recording; see 'duotape status'" in error_output
    assert "try again" not in error_output


def test_a_wait_that_runs_out_says_still_discarding(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.unit_stays_up = True
    assert run_discard(system, "--yes") == 1
    assert "duotape: still discarding after 180 s" in capsys.readouterr().err


def test_a_status_with_no_folder_says_busy(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "audio", STARTED_AT, folder=""))
    system = FakeDiscardSystem(paths)
    assert run_discard(system, "--yes") == 1
    assert f"duotape: {BUSY_MESSAGE}" in capsys.readouterr().err
    assert system.requested_ids == []


def test_a_unit_with_no_invocation_id_is_not_recording(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.current_invocation_id = None
    assert run_discard(system, "--yes") == 1
    assert "duotape: not recording" in capsys.readouterr().err


def test_an_end_that_is_not_cancelled_is_not_discarded(
    system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]
) -> None:
    system.status_after_the_wait = recording_status(SessionPhase.SAVED)
    assert run_discard(system, "--yes") == 1
    assert "duotape: not discarded: saved in" in capsys.readouterr().err


def test_an_unexpected_answer_is_not_a_discard(system: FakeDiscardSystem, capsys: pytest.CaptureFixture[str]) -> None:
    system.answer = "surprise"
    assert run_discard(system, "--yes") == 1
    assert "the supervisor answered 'surprise'" in capsys.readouterr().err


def test_asking_at_the_end_of_input_returns_an_empty_answer(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert ask_on_terminal("Discard? ") == ""
    assert capsys.readouterr().err == "Discard? "


def test_discard_is_not_a_desktop_command() -> None:
    from duotape.cli import DESKTOP_COMMANDS

    assert "discard" not in DESKTOP_COMMANDS
