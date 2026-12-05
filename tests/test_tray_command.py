from __future__ import annotations

import stat
from pathlib import Path

import pytest

from duotape.cli import CliDependencies, main
from duotape.config import Settings
from duotape.runtime_paths import RuntimePaths
from duotape.session_state import SessionPhase, SessionStatus, write_status
from duotape.systemd_units import SESSION_UNIT, TRAY_UNIT, ManagerStopState, UnitError, tray_unit_properties
from duotape.tray_command import launch_tray, start_resident_if_absent

LAUNCHER = Path("/opt/duotape/bin/duotape")
IDLE_SUMMARY = "duotape is in the tray"
IDLE_BODY = "Click its icon to start a recording."
RECORDING_BODY = "Stop it from its red icon or your key."
RECORDING_STARTED_AT = "2026-12-03T09:36:12"
NO_TRAY_SUMMARY = "duotape needs a tray icon area"
NO_TRAY_BODY = (
    "On GNOME, turn on the AppIndicator extension (see 'No tray icon' in the README). "
    "Until then, use duotape's right-click menu in the app grid, or your duotape key."
)


class FakeTraySystem:
    """The units, the notices and the marker file that ``duotape tray`` touches."""

    def __init__(self, tmp_path: Path) -> None:
        self.paths = RuntimePaths(tmp_path / "runtime")
        self.paths.root.mkdir()
        self.marker_file = tmp_path / "data" / "duotape" / "tray-introduced"
        self.unit_states = {TRAY_UNIT: "inactive", SESSION_UNIT: "inactive"}
        self.started: list[tuple[str, list[str], list[str]]] = []
        self.start_error: UnitError | None = None
        self.state_after_failed_start: str | None = None
        self.launch_notices: list[tuple[Path, str, str]] = []
        self.errors: list[str] = []
        # True: a tray shows icons; False: none does; None: it cannot be told (no PyGObject, no session bus).
        self.tray_host_presence: bool | None = True
        self.tray_host_questions = 0

    def dependencies(self) -> CliDependencies:
        return CliDependencies(
            paths=self.paths,
            load_settings=lambda: Settings(),
            unit_state=lambda unit: self.unit_states[unit],
            start_unit=self.start_unit,
            stop_unit=lambda *_arguments, **_options: None,
            notify=lambda summary, *_arguments, **_options: self.errors.append(summary),
            wall_clock=lambda: 0.0,
            find_launcher=lambda: LAUNCHER,
            environment={},
            close_leftover_obs=lambda: True,
            serve_buttons=lambda _notice, _buttons: True,
            is_interactive=lambda: False,
            ask=lambda _prompt: "",
            unit_invocation_id=lambda _unit: None,
            request_discard=lambda _invocation_id: "not-that-recording",
            notify_replacing=lambda id_file, summary, body: self.launch_notices.append((id_file, summary, body)),
            tray_introduced_marker_file=self.marker_file,
            read_tray_host_presence=self.read_tray_host_presence,
            is_call_running=lambda _settings: False,
            read_manager_stop_state=lambda: ManagerStopState.CANNOT_TELL,
            sleep=lambda _seconds: None,
        )

    def read_tray_host_presence(self) -> bool | None:
        self.tray_host_questions += 1
        return self.tray_host_presence

    def mark_as_introduced(self) -> None:
        self.marker_file.parent.mkdir(parents=True)
        self.marker_file.touch()

    def start_unit(self, unit: str, command: list[str], *, properties: list[str], **_options: object) -> None:
        self.started.append((unit, list(command), list(properties)))
        if self.start_error is not None:
            if self.state_after_failed_start is not None:
                self.unit_states[unit] = self.state_after_failed_start
            raise self.start_error
        self.unit_states[unit] = "active"

    def notice_texts(self) -> list[tuple[str, str]]:
        return [(summary, body) for _id_file, summary, body in self.launch_notices]

    def record(self, started_at: str = RECORDING_STARTED_AT) -> None:
        self.unit_states[SESSION_UNIT] = "active"
        write_status(self.paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", started_at, folder=""))


@pytest.fixture
def system(tmp_path: Path) -> FakeTraySystem:
    return FakeTraySystem(tmp_path)


def test_tray_starts_the_resident_unit(system: FakeTraySystem) -> None:
    assert launch_tray(system.dependencies()) == 0
    assert system.started == [(TRAY_UNIT, [str(LAUNCHER), "_tray"], tray_unit_properties())]


def test_the_first_launch_says_where_duotape_is(system: FakeTraySystem) -> None:
    assert launch_tray(system.dependencies()) == 0
    assert system.notice_texts() == [(IDLE_SUMMARY, IDLE_BODY)]
    assert system.launch_notices[0][0] == system.paths.launch_notice_id_file
    assert system.marker_file.exists()
    assert stat.S_IMODE(system.marker_file.parent.stat().st_mode) == 0o700


def test_a_later_launch_that_starts_the_resident_is_silent(system: FakeTraySystem) -> None:
    launch_tray(system.dependencies())
    system.launch_notices.clear()
    system.unit_states[TRAY_UNIT] = "inactive"
    assert launch_tray(system.dependencies()) == 0
    assert system.launch_notices == []
    assert len(system.started) == 2


@pytest.mark.parametrize("state", ["activating", "active", "reloading"])
@pytest.mark.parametrize("has_marker", [False, True], ids=["first launch", "later launch"])
def test_a_launch_while_the_resident_runs_says_it_is_in_the_tray(
    system: FakeTraySystem, state: str, has_marker: bool
) -> None:
    system.unit_states[TRAY_UNIT] = state
    if has_marker:
        system.marker_file.parent.mkdir(parents=True)
        system.marker_file.touch()
    assert launch_tray(system.dependencies()) == 0
    assert system.started == []
    assert system.notice_texts() == [(IDLE_SUMMARY, IDLE_BODY)]
    assert system.marker_file.exists()


@pytest.mark.parametrize("has_marker", [False, True], ids=["first launch", "later launch"])
def test_a_launch_during_a_recording_says_since_when(system: FakeTraySystem, has_marker: bool) -> None:
    system.unit_states[TRAY_UNIT] = "active"
    if has_marker:
        system.marker_file.parent.mkdir(parents=True)
        system.marker_file.touch()
    system.record()
    launch_tray(system.dependencies())
    assert system.notice_texts() == [("duotape is recording, since 09:36", RECORDING_BODY)]


def test_a_launch_that_starts_the_resident_during_a_recording_shows_the_recording_notice(
    system: FakeTraySystem,
) -> None:
    # The resident starts hidden during a recording, so no icon appears: without the notice a click shows nothing.
    system.marker_file.parent.mkdir(parents=True)
    system.marker_file.touch()
    system.record()
    launch_tray(system.dependencies())
    assert len(system.started) == 1
    assert system.notice_texts() == [("duotape is recording, since 09:36", RECORDING_BODY)]


def test_an_unreadable_start_time_drops_the_since(system: FakeTraySystem) -> None:
    system.unit_states[TRAY_UNIT] = "active"
    system.record(started_at="not a time")
    launch_tray(system.dependencies())
    assert system.notice_texts() == [("duotape is recording", RECORDING_BODY)]


def test_a_recording_without_a_status_file_still_says_it_is_recording(system: FakeTraySystem) -> None:
    system.unit_states[TRAY_UNIT] = "active"
    system.unit_states[SESSION_UNIT] = "activating"
    launch_tray(system.dependencies())
    assert system.notice_texts() == [("duotape is recording", RECORDING_BODY)]


def test_two_launches_at_once_start_one_resident(system: FakeTraySystem) -> None:
    # The other launch won: systemd refuses the name, and the state read again says the resident runs.
    system.start_error = UnitError("could not start duotape-tray: Unit duotape-tray.service was already loaded")
    system.state_after_failed_start = "active"
    assert launch_tray(system.dependencies()) == 0
    assert system.notice_texts() == [(IDLE_SUMMARY, IDLE_BODY)]


@pytest.mark.parametrize("state_after_the_error", ["deactivating", "failed", "inactive"])
def test_a_failed_start_of_the_resident_is_reported(
    system: FakeTraySystem, capsys: pytest.CaptureFixture[str], state_after_the_error: str
) -> None:
    system.start_error = UnitError("could not start duotape-tray: systemd-run is not installed")
    system.state_after_failed_start = state_after_the_error
    assert main(["tray"], system.dependencies()) == 1
    assert system.errors == ["duotape could not do that"]
    assert system.launch_notices == []
    assert "systemd-run is not installed" in capsys.readouterr().err
    assert not system.marker_file.exists()


def test_a_marker_that_cannot_be_written_does_not_fail_the_launch(system: FakeTraySystem) -> None:
    system.marker_file.parent.parent.write_text("a file where the data folder should be")
    assert launch_tray(system.dependencies()) == 0
    assert system.notice_texts() == [(IDLE_SUMMARY, IDLE_BODY)]


def test_start_resident_if_absent_is_silent_and_swallows_a_failure(system: FakeTraySystem) -> None:
    start_resident_if_absent(system.dependencies())
    assert [unit for unit, _command, _properties in system.started] == [TRAY_UNIT]
    assert system.launch_notices == []
    assert not system.marker_file.exists()
    system.unit_states[TRAY_UNIT] = "inactive"
    system.start_error = UnitError("no systemd")
    start_resident_if_absent(system.dependencies())
    assert system.errors == []


@pytest.mark.parametrize("has_marker", [False, True], ids=["first launch", "later launch"])
def test_a_launch_that_starts_the_resident_without_a_tray_shows_nothing(
    system: FakeTraySystem, has_marker: bool
) -> None:
    # The resident's own notice, with its "Start recording" button, follows once its wait for a tray ends.
    system.tray_host_presence = False
    if has_marker:
        system.mark_as_introduced()
    assert launch_tray(system.dependencies()) == 0
    assert len(system.started) == 1
    assert system.launch_notices == []
    assert system.marker_file.exists()


@pytest.mark.parametrize("state", ["activating", "active", "reloading"])
@pytest.mark.parametrize("has_marker", [False, True], ids=["first launch", "later launch"])
def test_a_launch_while_the_resident_runs_without_a_tray_says_a_tray_is_needed(
    system: FakeTraySystem, state: str, has_marker: bool
) -> None:
    # A resident started hidden never says it, and one still waiting for a tray has not yet: "Click its icon" would
    # point at an icon nobody can see.
    system.tray_host_presence = False
    system.unit_states[TRAY_UNIT] = state
    if has_marker:
        system.mark_as_introduced()
    assert launch_tray(system.dependencies()) == 0
    assert system.started == []
    assert system.launch_notices == [(system.paths.launch_notice_id_file, NO_TRAY_SUMMARY, NO_TRAY_BODY)]
    assert system.marker_file.exists()


@pytest.mark.parametrize("tray_unit_state", ["inactive", "active"], ids=["just started", "already running"])
def test_a_tray_check_that_cannot_answer_says_it_is_in_the_tray(system: FakeTraySystem, tray_unit_state: str) -> None:
    system.tray_host_presence = None
    system.unit_states[TRAY_UNIT] = tray_unit_state
    assert launch_tray(system.dependencies()) == 0
    assert system.notice_texts() == [(IDLE_SUMMARY, IDLE_BODY)]
    assert system.marker_file.exists()


def test_a_later_launch_that_starts_the_resident_when_the_tray_check_cannot_answer_is_silent(
    system: FakeTraySystem,
) -> None:
    system.tray_host_presence = None
    system.mark_as_introduced()
    assert launch_tray(system.dependencies()) == 0
    assert len(system.started) == 1
    assert system.launch_notices == []


@pytest.mark.parametrize("tray_host_presence", [False, None], ids=["no tray", "cannot tell"])
@pytest.mark.parametrize("tray_unit_state", ["inactive", "active"], ids=["just started", "already running"])
def test_a_launch_during_a_recording_does_not_ask_for_a_tray(
    system: FakeTraySystem, tray_host_presence: bool | None, tray_unit_state: str
) -> None:
    system.tray_host_presence = tray_host_presence
    system.unit_states[TRAY_UNIT] = tray_unit_state
    system.record()
    assert launch_tray(system.dependencies()) == 0
    assert system.tray_host_questions == 0
    assert system.notice_texts() == [("duotape is recording, since 09:36", RECORDING_BODY)]
