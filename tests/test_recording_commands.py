"""``duotape toggle``, ``start`` and ``stop``: the session unit started or stopped, a title, a stop waited for."""

from __future__ import annotations

import dataclasses
import json
import stat
from collections.abc import Callable, Sequence

import pytest

from duotape.cli import main
from duotape.config import Settings
from duotape.package_data import ICON_APP
from duotape.recording_commands import ALREADY_RECORDING_MESSAGE
from duotape.runtime_paths import RuntimePaths
from duotape.session_request import take_session_title
from duotape.session_state import SessionPhase, SessionStatus, read_status, write_status
from duotape.session_wait import BUSY_MESSAGE, describe_saved_session
from duotape.systemd_units import SESSION_UNIT, TRAY_UNIT, UnitError
from fakes import FAKE_LAUNCHER as LAUNCHER
from test_cli import DISCARD_ITEMS_LEFT, FAKE_NOW_S, FakeSystem, no_launcher, raise_config_error

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")


def test_toggle_starts_when_status_stale(paths: RuntimePaths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", "2026-11-24T14:00", "/r/x"))
    system = FakeSystem(paths, unit_state="inactive")
    assert main(["toggle"], system.dependencies()) == 0
    unit, command = system.started[0]
    assert unit == SESSION_UNIT
    assert command[:2] == [str(LAUNCHER), "_session"]
    assert "--mode=audio" in command
    assert system.stopped == []


def test_toggle_stops_when_active(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["toggle"], system.dependencies()) == 0
    assert system.stopped == [(SESSION_UNIT, False)]
    assert system.started == []


def test_toggle_ignores_a_second_press_within_the_debounce_window(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="inactive")
    main(["toggle"], system.dependencies())
    system.now_s = FAKE_NOW_S + 1
    main(["toggle"], system.dependencies())
    assert system.stopped == []
    system.now_s = FAKE_NOW_S + 3
    main(["toggle"], system.dependencies())
    assert system.stopped == [(SESSION_UNIT, False)]


def test_toggle_busy_while_saving(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    main(["toggle"], system.dependencies())
    assert system.started == [] and system.stopped == []
    assert system.notifications and "saving" in system.notifications[0].lower()


def test_cli_parses_start_flags(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    main(
        ["start", "--audio-only", "--language", "he", "--title", "Board call", "--no-transcribe"], system.dependencies()
    )
    _unit, command = system.started[0]
    assert command[2:] == ["--mode=audio", "--language=he", "--no-transcribe"]
    assert take_session_title(paths) == "Board call"


def test_start_refuses_when_active(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["start"], system.dependencies()) == 1
    assert system.started == []


def test_stop_without_transcript_writes_request(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["stop", "--no-transcribe"], system.dependencies()) == 0
    assert json.loads(paths.stop_request_file.read_text())["transcribe"] is False
    assert system.stopped == [(SESSION_UNIT, False)]


def test_stop_when_idle_is_harmless(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="inactive")
    assert main(["stop"], system.dependencies()) == 0
    assert system.stopped == []


def test_stop_while_saving_waits_with_wait(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    states = iter(["deactivating", "deactivating", "inactive"])
    dependencies = system.dependencies()
    dependencies.unit_state = lambda _unit: next(states, "inactive")
    assert main(["stop", "--wait"], dependencies) == 0
    assert system.stopped == []
    assert "saving" in capsys.readouterr().out.lower()
    assert next(states, "drained") == "drained"


def test_stop_while_saving_without_wait_says_so(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    assert main(["stop"], system.dependencies()) == 0
    assert "saving" in capsys.readouterr().out.lower()


def test_stop_wait_queues_the_stop_then_polls_until_saved(paths: RuntimePaths) -> None:
    # A video session's stop (OBS saves, then closes) can outlast systemctl's 15 s call timeout (2026-11-24).
    system = FakeSystem(paths, unit_state="active")
    states = iter(["active", "deactivating", "deactivating", "inactive"])
    dependencies = system.dependencies()
    dependencies.unit_state = lambda _unit: next(states, "inactive")
    assert main(["stop", "--wait"], dependencies) == 0
    assert system.stopped == [(SESSION_UNIT, False)]
    assert next(states, "drained") == "drained"


def test_toggle_stops_a_recording_when_the_config_is_invalid(
    paths: RuntimePaths, desktop_notifications: list[str]
) -> None:
    # A typo saved in the config file during a recording must not leave the key unable to stop it.
    system = FakeSystem(paths, unit_state="active")
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(["toggle"], dependencies) == 0
    assert system.stopped == [(SESSION_UNIT, False)]
    assert desktop_notifications == []


def test_toggle_reports_an_invalid_config_when_it_would_start(
    paths: RuntimePaths, desktop_notifications: list[str]
) -> None:
    system = FakeSystem(paths, unit_state="inactive")
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(["toggle"], dependencies) == 1
    assert system.started == []
    assert system.notifications == ["duotape could not do that"]
    assert desktop_notifications == []


def test_start_marks_the_session_starting_before_the_unit_exists(paths: RuntimePaths) -> None:
    # If the unit dies before its supervisor writes a status, this mark is all the after-session step has to go on.
    system = FakeSystem(paths)
    phases_seen_by_systemd: list[SessionPhase | None] = []

    def start_unit_noting_the_status(unit: str, command: Sequence[str], **options: object) -> None:
        status = read_status(paths.status_file)
        phases_seen_by_systemd.append(status.phase if status else None)
        system.start_unit(unit, command, **options)

    dependencies = system.dependencies()
    dependencies.start_unit = start_unit_noting_the_status
    assert main(["start", "--audio-only"], dependencies) == 0
    assert phases_seen_by_systemd == [SessionPhase.STARTING]
    status = read_status(paths.status_file)
    assert status is not None and status.mode == "audio" and status.folder == ""


def test_a_refused_unit_start_marks_the_session_failed(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)

    def refuse_to_start(unit: str, command: Sequence[str], **options: object) -> None:
        raise UnitError("could not start duotape-session: unit already loaded")

    dependencies = system.dependencies()
    dependencies.start_unit = refuse_to_start
    assert main(["toggle"], dependencies) == 1
    assert system.notifications == ["duotape could not do that"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_the_title_reaches_the_session_in_a_private_file_not_its_arguments(paths: RuntimePaths) -> None:
    # Every local user can read a process's arguments, and the session's ran for the whole meeting.
    system = FakeSystem(paths)
    main(["start", "--title=-1 on 1 $HOME", "--audio-only"], system.dependencies())
    _unit, command = system.started[0]
    assert not any("on 1" in argument for argument in command)
    assert stat.S_IMODE(paths.session_request_file.stat().st_mode) == 0o600
    assert take_session_title(paths) == "-1 on 1 $HOME"
    assert not paths.session_request_file.exists()


def test_a_refused_session_unit_leaves_no_title_behind(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)

    def refuse_to_start(unit: str, command: Sequence[str], **options: object) -> None:
        raise UnitError("could not start duotape-session: unit already loaded")

    dependencies = system.dependencies()
    dependencies.start_unit = refuse_to_start
    main(["start", "--title", "Board call"], dependencies)
    assert not paths.session_request_file.exists()


def test_a_title_that_cannot_be_written_is_reported_without_a_starting_mark(paths: RuntimePaths) -> None:
    # A STARTING mark with no unit behind it would never be replaced.
    paths.session_request_file.mkdir()
    (paths.session_request_file / "blocker").write_text("", encoding="utf-8")
    system = FakeSystem(paths)
    assert main(["start", "--title", "Board call"], system.dependencies()) == 1
    assert not system.started
    assert not paths.status_file.exists()


def test_a_start_without_a_launcher_is_reported_and_leaves_nothing_behind(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    system = FakeSystem(paths)
    dependencies = system.dependencies()
    dependencies.find_launcher = no_launcher
    assert main(["start", "--title", "Board call"], dependencies) == 1
    assert "cannot find the duotape command" in capsys.readouterr().err
    assert system.notifications == ["duotape could not do that"]
    assert system.started == []
    assert not paths.status_file.exists()
    assert take_session_title(paths) is None


def test_start_while_recording_says_so_on_the_terminal(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["start"], system.dependencies()) == 1
    assert f"duotape: {ALREADY_RECORDING_MESSAGE}\n" in capsys.readouterr().err
    assert system.notifications == ["Already recording"]


def test_start_while_busy_says_so_on_the_terminal(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="activating")
    assert main(["start"], system.dependencies()) == 1
    assert f"duotape: {BUSY_MESSAGE}\n" in capsys.readouterr().err
    assert system.notifications == ["duotape is still starting or saving"]


def test_stop_wait_says_where_the_recording_was_saved(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="active")
    dependencies = system.dependencies()

    def stop_unit_and_finish_saving(unit: str, *, wait: bool) -> None:
        system.stop_unit(unit, wait=wait)
        system.state = "inactive"
        write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "audio", "2026-11-30T10:00", "/r/standup"))

    dependencies.stop_unit = stop_unit_and_finish_saving
    assert main(["stop", "--wait"], dependencies) == 0
    assert capsys.readouterr().out.endswith("saved in /r/standup\n")


def test_stop_wait_that_times_out_does_not_claim_a_save(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # `duotape stop --wait && rsync …` must not go on while the files are still being written.
    system = FakeSystem(paths, unit_state="deactivating")
    write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "audio", "t", "/r/old"))
    assert main(["stop", "--wait"], system.dependencies()) == 1
    output = capsys.readouterr()
    assert "still saving after" in output.err
    assert "saved in" not in output.out + output.err


def stop_unit_ending_in(system: FakeSystem, paths: RuntimePaths, final_status: SessionStatus) -> Callable[..., None]:
    """Return a stop that leaves the unit inactive and the session's status at ``final_status``."""

    def stop_unit_and_finish(unit: str, *, wait: bool) -> None:
        system.stop_unit(unit, wait=wait)
        system.state = "inactive"
        write_status(paths.status_file, final_status)

    return stop_unit_and_finish


@pytest.mark.parametrize(
    ("final_phase", "expected_exit_code"),
    [(SessionPhase.SAVED, 0), (SessionPhase.CANCELLED, 0), (SessionPhase.FAILED, 1)],
)
def test_stop_wait_exits_1_only_after_a_failed_recording(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], final_phase: SessionPhase, expected_exit_code: int
) -> None:
    system = FakeSystem(paths, unit_state="active")
    dependencies = system.dependencies()
    final_status = SessionStatus(final_phase, "audio", "2026-11-30T10:00", "/r/standup")
    dependencies.stop_unit = stop_unit_ending_in(system, paths, final_status)
    assert main(["stop", "--wait"], dependencies) == expected_exit_code
    output = capsys.readouterr()
    # A failure goes to stderr with its exit code of 1; a result to stdout.
    failure_stream = output.err if final_phase is SessionPhase.FAILED else output.out
    assert describe_saved_session(final_status) in failure_stream


@pytest.mark.parametrize(
    ("final_phase", "expected_exit_code"),
    [(SessionPhase.SAVED, 0), (SessionPhase.FAILED, 1)],
)
def test_stop_wait_while_already_stopping_reports_the_save(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], final_phase: SessionPhase, expected_exit_code: int
) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    final_status = SessionStatus(final_phase, "audio", "2026-11-30T10:00", "/r/standup")
    dependencies = system.dependencies()

    def finish_saving(_seconds: float) -> None:
        system.state = "inactive"
        write_status(paths.status_file, final_status)

    dependencies.sleep = finish_saving
    assert main(["stop", "--wait"], dependencies) == expected_exit_code
    output = capsys.readouterr()
    assert describe_saved_session(final_status) in output.out + output.err
    assert system.stopped == []


def test_stop_while_a_discard_runs_says_discarding(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    discarding_status = SessionStatus(
        SessionPhase.RECORDING, "audio", "2026-11-30T10:00", "/r/standup", is_discard_requested=True
    )
    write_status(paths.status_file, discarding_status)
    assert main(["stop"], system.dependencies()) == 0
    assert capsys.readouterr().out == "duotape: already stopping; discarding the recording\n"
    assert system.stopped == []


@pytest.mark.parametrize(
    ("items_left", "expected_line", "expected_exit_code"),
    [
        ([], "duotape: discarded; nothing was saved", 0),
        (DISCARD_ITEMS_LEFT, f"duotape: discarded, with problems: {' '.join(DISCARD_ITEMS_LEFT)}", 1),
    ],
    ids=["clean", "with-problems"],
)
def test_stop_wait_during_a_discard_reports_the_discard(
    paths: RuntimePaths,
    capsys: pytest.CaptureFixture[str],
    items_left: list[str],
    expected_line: str,
    expected_exit_code: int,
) -> None:
    # A script's `duotape stop --wait && …` must not take a discard for a save, nor one that left files for a clean one.
    system = FakeSystem(paths, unit_state="deactivating")
    discarding_status = SessionStatus(
        SessionPhase.RECORDING, "audio", "2026-11-30T10:00", "/r/standup", is_discard_requested=True
    )
    write_status(paths.status_file, discarding_status)
    discarded_status = dataclasses.replace(
        discarding_status, phase=SessionPhase.CANCELLED, folder="", warnings=items_left
    )
    dependencies = system.dependencies()

    def finish_discarding(_seconds: float) -> None:
        system.state = "inactive"
        write_status(paths.status_file, discarded_status)

    dependencies.sleep = finish_discarding
    assert main(["stop", "--wait"], dependencies) == expected_exit_code
    output = capsys.readouterr()
    assert output.out.startswith("duotape: already stopping; discarding the recording\n")
    # A discard that left something goes to stderr with its exit code of 1, as a failed recording does.
    result_stream = output.err if expected_exit_code else output.out
    assert expected_line in result_stream
    assert "saving" not in output.out + output.err


def test_stop_wait_that_times_out_during_a_discard_says_still_discarding(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    discarding_status = SessionStatus(
        SessionPhase.RECORDING, "audio", "2026-11-30T10:00", "/r/standup", is_discard_requested=True
    )
    write_status(paths.status_file, discarding_status)
    assert main(["stop", "--wait"], system.dependencies()) == 1
    output = capsys.readouterr()
    assert "still discarding after" in output.err
    assert "saving" not in output.out + output.err


def test_toggle_while_busy_says_so_on_the_terminal(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    # The README offers `duotape toggle` as a terminal command; while busy it does nothing, as `start` does.
    system = FakeSystem(paths, unit_state="deactivating")
    assert main(["toggle"], system.dependencies()) == 1
    assert capsys.readouterr().err == f"duotape: {BUSY_MESSAGE}\n"
    assert system.notifications == ["duotape is still starting or saving"]


@pytest.mark.parametrize("unit_state", ["active", "activating"])
def test_the_notices_that_are_not_failures_show_the_app_icon(paths: RuntimePaths, unit_state: str) -> None:
    system = FakeSystem(paths, unit_state=unit_state)
    assert main(["start"], system.dependencies()) == 1
    assert system.notification_icons == [ICON_APP]


def started_units(system: FakeSystem) -> list[str]:
    return [unit for unit, _command in system.started]


def test_a_launcher_start_also_starts_the_resident(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    assert (
        main(["start", "--from-launcher", "--audio-only"], system.dependencies(Settings(launcher_stay_in_tray=True)))
        == 0
    )
    assert started_units(system) == [SESSION_UNIT, TRAY_UNIT]
    assert system.started[1][1] == [str(LAUNCHER), "_tray"]
    assert system.launch_notices == []


def test_stay_in_tray_false_leaves_no_resident(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    assert main(["start", "--from-launcher"], system.dependencies(Settings(launcher_stay_in_tray=False))) == 0
    assert started_units(system) == [SESSION_UNIT]


def test_the_key_and_a_terminal_start_never_start_the_resident(paths: RuntimePaths) -> None:
    key = FakeSystem(paths)
    assert main(["toggle"], key.dependencies(Settings(launcher_stay_in_tray=True))) == 0
    assert started_units(key) == [SESSION_UNIT]
    terminal = FakeSystem(paths)
    assert main(["start"], terminal.dependencies(Settings(launcher_stay_in_tray=True))) == 0
    assert started_units(terminal) == [SESSION_UNIT]


@pytest.mark.parametrize("state", ["active", "activating", "deactivating"])
def test_a_refused_launcher_start_leaves_no_resident(paths: RuntimePaths, state: str) -> None:
    system = FakeSystem(paths, unit_state=state)
    assert main(["start", "--from-launcher"], system.dependencies()) == 1
    assert started_units(system) == []


def test_a_failed_launcher_start_leaves_no_resident(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    attempted_units: list[str] = []

    def refuse_only_the_session(unit: str, command: Sequence[str], **options: object) -> None:
        attempted_units.append(unit)
        if unit == SESSION_UNIT:
            raise UnitError("could not start duotape-session: refused")
        system.start_unit(unit, command, **options)

    dependencies = dataclasses.replace(system.dependencies(), start_unit=refuse_only_the_session)
    assert main(["start", "--from-launcher"], dependencies) == 1
    assert attempted_units == [SESSION_UNIT]
    assert system.tray_state == "inactive"
