from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest

from duotape.config import ConfigError, Settings
from duotape.notifications import Urgency
from duotape.package_data import ICON_IDLE, ICON_RECORDING, ICON_WARNING, ICON_WORKING
from duotape.recording_folder import LISTENING_COPY_SUFFIX, recording_file
from duotape.session_state import SessionPhase, SessionStatus
from duotape.transcription_phase import TranscriptionPhase, TranscriptionProgress
from duotape.tray_menu import (
    OPEN_LAST_RECORDING_ITEM_ID,
    OPEN_MEETING_FOLDER_ITEM_OFFSET,
    OPEN_RECORDINGS_ITEM_ID,
    PLAY_ITEM_OFFSET,
    QUIT_ITEM_ID,
    RECENT_RECORDINGS_ITEM_ID,
    START_CONFIGURED_ITEM_ID,
    START_OTHER_ITEM_ID,
    MenuItem,
)
from duotape.tray_resident import (
    INSTALLATION_CHECK_INTERVAL_S,
    LAUNCHER_GONE_CONFIRM_S,
    NO_TRAY_BUTTON_WAIT_S,
    NO_TRAY_NOTICE_KEY,
    TRAY_HOST_WAIT_S,
    ResidentDependencies,
    TrayResident,
    available_start_modes,
)
from fakes import FakeNotifier, FakeScheduler, FakeTray


class ReExecutedError(Exception):
    """Stands in for a successful exec: the real call never returns."""


MAKING = TranscriptionProgress(TranscriptionPhase.MAKING, "09:36")
WAITING = TranscriptionProgress(TranscriptionPhase.WAITING, "09:36")
# What ``obs_setup.is_meeting_setup_complete`` raises on a scene collection of another shape, or one it cannot read.
OBS_CHECK_ERRORS = [
    AttributeError("'list' object has no attribute 'get'"),
    TypeError("string indices must be integers, not 'str'"),
    PermissionError(13, "Permission denied"),
    IsADirectoryError(21, "Is a directory"),
    UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
]
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0
VIDEO_START_LABEL = "Start recording (video + audio)"
AUDIO_START_LABEL = "Start recording (audio only)"


class Harness:
    def __init__(self, tmp_path: Path, *, tray_available: bool = True, buttons: bool = True) -> None:
        self.events: list[str] = []
        self.scheduler = FakeScheduler()
        self.notifier = FakeNotifier(self.events, can_show_buttons=buttons)
        self.settings = Settings(recordings_dir=tmp_path / "recordings")
        self.config_error: ConfigError | None = None
        self.is_obs_set_up = False
        self.obs_check_error: Exception | None = None
        self.status: SessionStatus | None = None
        self.transcriptions: list[TranscriptionProgress] = []
        self.fingerprint: tuple[int, int] | None = (1, 1)
        self.started: list[str] = []
        self.opened: list[Path] = []
        self.opened_files: list[Path] = []
        self.made: list[Path] = []
        self.make_folder_error: OSError | None = None
        self.quits: list[int] = []
        self.re_executions = 0
        self.does_exec_succeed = False
        self.catch_up_failure: Exception | None = None
        self.tray_available = tray_available
        self.trays: list[FakeTray] = []
        self.resident = TrayResident(
            ResidentDependencies(
                load_settings=self._load_settings,
                read_status=lambda: self.status,
                is_obs_set_up=self._is_obs_set_up,
                make_tray=self._make_tray,
                notifier=self.notifier,
                start_recording=self.started.append,
                open_folder=self.opened.append,
                open_file=self.opened_files.append,
                make_private_folder=self._make_private_folder,
                read_transcriptions=lambda: list(self.transcriptions),
                installation_fingerprint=lambda: self.fingerprint,
                re_execute=self._re_execute,
                quit=self.quits.append,
                call_later=self.scheduler.call_later,
                start_catch_up=self._start_catch_up,
            )
        )

    def _start_catch_up(self) -> None:
        self.events.append("catch-up")
        if self.catch_up_failure is not None:
            raise self.catch_up_failure

    def _load_settings(self) -> Settings:
        if self.config_error is not None:
            raise self.config_error
        return self.settings

    def _make_private_folder(self, folder: Path) -> None:
        if self.make_folder_error is not None:
            raise self.make_folder_error
        self.made.append(folder)

    def _is_obs_set_up(self, _settings: Settings) -> bool:
        if self.obs_check_error is not None:
            raise self.obs_check_error
        return self.is_obs_set_up

    def _make_tray(self, on_menu_item, on_host_lost, on_host_returned, refresh_menu) -> FakeTray:
        tray = FakeTray(
            self.events, on_menu_item, on_host_lost, on_host_returned, refresh_menu, available=self.tray_available
        )
        self.trays.append(tray)
        return tray

    def _re_execute(self) -> None:
        self.re_executions += 1
        if self.does_exec_succeed:
            raise ReExecutedError

    @property
    def tray(self) -> FakeTray:
        return self.trays[0]

    def fire_all_timers(self) -> None:
        """Fire each timer pending now once; timers they set (the installation check repeats) wait."""
        for delay_s, callback in list(self.scheduler.pending):
            self.scheduler.pending.remove((delay_s, callback))
            callback()

    def count(self, event: str) -> int:
        return self.events.count(event)


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    return Harness(tmp_path)


class CallingBackHarness(Harness):
    """A harness whose tray calls back while it is built: it asks for the menu, loses and regains a host, is clicked."""

    def __init__(self, tmp_path: Path) -> None:
        self.menu_while_built: list[MenuItem] = []
        super().__init__(tmp_path)

    def _make_tray(self, on_menu_item, on_host_lost, on_host_returned, refresh_menu) -> FakeTray:
        tray = super()._make_tray(on_menu_item, on_host_lost, on_host_returned, refresh_menu)
        self.menu_while_built = list(refresh_menu())
        on_host_lost()
        on_host_returned()
        on_menu_item(START_CONFIGURED_ITEM_ID)
        return tray


def test_the_tray_may_call_back_while_the_resident_is_built(tmp_path: Path) -> None:
    # A tray icon may be asked for its menu (a host's AboutToShow) as soon as it exists: the resident must be whole by
    # then. A click before the first show does nothing, as any click while hidden.
    harness = CallingBackHarness(tmp_path)
    assert harness.menu_while_built[0].label == "Not recording"
    assert harness.started == []
    harness.resident.start("inactive")
    assert harness.tray.is_shown()


def test_the_start_starts_the_catch_up_of_missed_work_once_after_showing(harness: Harness) -> None:
    harness.resident.start("inactive")
    assert harness.events.count("catch-up") == 1
    assert harness.events.index("tray.show") < harness.events.index("catch-up")
    harness.resident.on_session_state("active")
    harness.resident.on_session_state("inactive")
    harness.fire_all_timers()
    assert harness.events.count("catch-up") == 1


@pytest.mark.parametrize("state", ["activating", "active", "deactivating"])
def test_the_start_starts_the_catch_up_during_a_session_too(harness: Harness, state: str) -> None:
    # The catch-up waits for that session's end, or leaves the work to the catch-up its save starts.
    harness.resident.start(state)
    assert harness.events == ["catch-up"]


def test_a_catch_up_that_cannot_start_is_logged_and_the_resident_still_shows(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.catch_up_failure = OSError(2, "No such file or directory")
    with caplog.at_level(logging.ERROR):
        harness.resident.start("inactive")
    assert harness.tray.is_shown()
    assert harness.quits == []
    assert "could not start the catch-up of missed work" in caplog.text


def test_a_resident_started_during_a_session_stays_hidden(harness: Harness) -> None:
    harness.resident.start("active")
    assert harness.count("tray.show") == 0
    assert harness.tray.states == []


@pytest.mark.parametrize("state", ["activating", "active", "deactivating"])
def test_the_resident_hides_while_a_session_exists(harness: Harness, state: str) -> None:
    harness.resident.start("inactive")
    harness.resident.on_session_state(state)
    assert harness.events[-1] == "tray.hide"
    assert not harness.tray.is_shown()


@pytest.mark.parametrize("ending_state", ["inactive", "failed"])
def test_the_resident_shows_again_when_the_session_unit_is_inactive_or_failed(
    harness: Harness, ending_state: str
) -> None:
    harness.resident.start("active")
    harness.resident.on_session_state("deactivating")
    harness.resident.on_session_state(ending_state)
    assert harness.tray.is_shown()
    assert harness.tray.states[-1] == ICON_IDLE


def test_a_tray_that_returns_during_a_session_keeps_the_resident_hidden(harness: Harness) -> None:
    harness.resident.start("active")
    harness.tray.on_host_returned()
    assert harness.count("tray.show") == 0
    assert harness.tray.states == []


def test_a_stray_host_return_while_hidden_neither_shows_nor_draws(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.resident.on_session_state("active")
    draws = len(harness.tray.states)
    shows = harness.count("tray.show")
    harness.tray.on_host_returned()
    assert (len(harness.tray.states), harness.count("tray.show")) == (draws, shows)


def test_losing_the_tray_never_quits_the_resident(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.tray.on_host_lost()
    assert harness.quits == []
    assert harness.notifier.shown == []
    assert "tray.hide" not in harness.events
    harness.fire_all_timers()
    assert harness.quits == []
    harness.transcriptions = [WAITING]
    harness.tray.on_host_returned()
    assert harness.tray.states[-1] == ICON_WORKING
    assert harness.tray.status_lines[-1] == "The transcript of 09:36 waits for the call to end"


def test_a_session_that_ends_with_no_tray_leaves_the_resident_waiting_silently(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.resident.on_session_state("active")
    harness.tray.on_host_lost()
    harness.resident.on_session_state("deactivating")
    harness.tray.available = False
    harness.resident.on_session_state("inactive")
    harness.fire_all_timers()
    assert harness.quits == []
    assert harness.notifier.shown == []
    draws = len(harness.tray.states)
    harness.tray.on_host_returned()
    assert len(harness.tray.states) == draws + 1
    assert harness.tray.states[-1] == ICON_IDLE


def test_a_resident_started_hidden_never_runs_the_no_tray_path(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("active")
    harness.resident.on_session_state("inactive")
    harness.fire_all_timers()
    assert harness.quits == []
    assert harness.notifier.shown == []


@pytest.mark.parametrize("session_state_at_start", ["inactive", "active"], ids=["shown at start", "hidden at start"])
def test_the_icon_is_never_exported_with_the_recording_look(harness: Harness, session_state_at_start: str) -> None:
    # The tray icon starts with the recording look: a show before the first draw would export a red icon while
    # nothing records.
    harness.resident.start(session_state_at_start)
    harness.resident.on_session_state("active")
    harness.resident.on_session_state("inactive")
    assert harness.tray.exported_icons
    assert ICON_RECORDING not in harness.tray.exported_icons
    assert set(harness.tray.exported_icons) == {ICON_IDLE}


@pytest.mark.parametrize("error", OBS_CHECK_ERRORS, ids=lambda error: type(error).__name__)
@pytest.mark.parametrize("session_state_at_start", ["inactive", "active"], ids=["shown at start", "hidden at start"])
def test_an_obs_check_that_raises_shows_the_idle_icon_without_the_video_item(
    harness: Harness, error: Exception, session_state_at_start: str
) -> None:
    harness.obs_check_error = error
    harness.settings = Settings(recordings_dir=harness.settings.recordings_dir, default_mode="video")
    harness.resident.start(session_state_at_start)
    harness.resident.on_session_state("inactive")  # a session that ended, or the 30 s recheck
    assert harness.tray.is_shown()
    assert harness.tray.exported_icons == [ICON_IDLE]
    assert harness.tray.states[-1] == ICON_IDLE
    assert AUDIO_START_LABEL in harness.tray.menu_labels[-1]
    assert VIDEO_START_LABEL not in harness.tray.menu_labels[-1]
    assert START_OTHER_ITEM_ID not in [item.item_id for item in harness.resident.menu()]  # the host's AboutToShow
    harness.tray.on_menu_item(START_CONFIGURED_ITEM_ID)
    assert harness.started == ["audio"]


def test_an_obs_check_that_keeps_raising_is_logged_once(harness: Harness, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger="duotape.tray_resident")
    harness.obs_check_error = OBS_CHECK_ERRORS[0]
    harness.resident.start("inactive")
    for _recheck in range(3):
        harness.resident.on_session_state("inactive")
    harness.resident.menu()
    obs_warnings = [record for record in caplog.records if "OBS" in record.getMessage()]
    assert len(obs_warnings) == 1
    harness.obs_check_error = None
    harness.is_obs_set_up = True
    harness.resident.on_session_state("inactive")
    assert VIDEO_START_LABEL in harness.tray.menu_labels[-1]


def test_the_status_file_never_decides_visibility(harness: Harness, tmp_path: Path) -> None:
    harness.status = SessionStatus(SessionPhase.RECORDING, "audio", "2026-12-02T09:36:00", str(tmp_path))
    harness.resident.start("inactive")
    assert harness.tray.is_shown()


def test_the_resident_waits_twenty_seconds_for_a_tray(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    assert TRAY_HOST_WAIT_S in harness.scheduler.delays()
    assert harness.notifier.shown == []
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    assert harness.notifier.shown[-1]["summary"] == "duotape needs a tray icon area"


def test_a_tray_within_the_wait_cancels_the_notice(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.tray.on_host_returned()
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    assert harness.notifier.shown == []
    assert harness.quits == []


def test_the_no_tray_notice_offers_a_start_when_buttons_work(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    notice = harness.notifier.shown[-1]
    assert [label for _id, label in notice["actions"]] == ["Start recording"]
    action_id = notice["actions"][0][0]
    notice["on_action"](action_id)
    assert harness.started == ["audio"]
    assert harness.quits == [0]


def test_the_no_tray_notice_waits_two_minutes_then_quits(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    assert harness.quits == []
    harness.scheduler.fire(NO_TRAY_BUTTON_WAIT_S)
    assert harness.quits == [0]


def test_a_tray_that_appears_during_the_two_minute_wait_closes_the_notice_and_stays(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    harness.tray.on_host_returned()
    assert NO_TRAY_NOTICE_KEY not in harness.notifier.showing
    harness.scheduler.fire(NO_TRAY_BUTTON_WAIT_S)
    assert harness.quits == []


def test_without_buttons_the_resident_quits_right_after_the_notice(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False, buttons=False)
    harness.resident.start("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    assert harness.notifier.shown[-1]["summary"] == "duotape needs a tray icon area"
    assert "actions" not in harness.notifier.shown[-1]
    assert harness.quits == [0]


def test_the_menu_starts_with_an_explicit_mode(harness: Harness) -> None:
    harness.is_obs_set_up = True
    harness.settings = Settings(recordings_dir=harness.settings.recordings_dir, default_mode="video")
    harness.resident.start("inactive")
    harness.tray.on_menu_item(START_CONFIGURED_ITEM_ID)
    harness.tray.on_menu_item(START_OTHER_ITEM_ID)
    assert harness.started == ["video", "audio"]


def test_video_is_offered_only_when_obs_is_set_up(harness: Harness) -> None:
    harness.resident.start("inactive")
    assert [item.item_id for item in harness.resident.menu()].count(START_OTHER_ITEM_ID) == 0
    harness.is_obs_set_up = True
    assert [item.item_id for item in harness.resident.menu()].count(START_OTHER_ITEM_ID) == 1
    assert available_start_modes("video", False) == ("audio",)
    assert available_start_modes("audio", True) == ("audio", "video")


def test_the_menu_is_rebuilt_from_the_current_config(harness: Harness) -> None:
    harness.is_obs_set_up = True
    harness.resident.start("inactive")
    first = [item.label for item in harness.resident.menu()]
    harness.settings = Settings(recordings_dir=harness.settings.recordings_dir, default_mode="video")
    second = [item.label for item in harness.resident.menu()]
    assert first != second
    assert second[2] == "Start recording (video + audio)"


def test_a_config_error_while_building_the_menu_falls_back_to_defaults(harness: Harness) -> None:
    harness.config_error = ConfigError("bad")
    harness.resident.start("inactive")
    assert harness.tray.is_shown()
    harness.tray.on_menu_item(START_CONFIGURED_ITEM_ID)
    assert harness.started == ["audio"]


def test_open_recordings_folder_creates_it_privately(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.tray.on_menu_item(OPEN_RECORDINGS_ITEM_ID)
    assert harness.made == [harness.settings.recordings_dir]
    assert harness.opened == [harness.settings.recordings_dir]


@pytest.mark.parametrize("does_folder_exist", [True, False], ids=["folder there", "folder missing"])
def test_a_recordings_folder_that_cannot_be_made_private_is_logged_and_opened_when_there(
    harness: Harness, caplog: pytest.LogCaptureFixture, does_folder_exist: bool
) -> None:
    # A FAT drive refuses the chmod of a folder that is there; a parent that cannot be written to leaves none.
    caplog.set_level(logging.WARNING, logger="duotape.tray_resident")
    recordings_dir = harness.settings.recordings_dir
    if does_folder_exist:
        recordings_dir.mkdir()
    harness.make_folder_error = PermissionError(1, "Operation not permitted", str(recordings_dir))
    harness.resident.start("inactive")
    harness.tray.on_menu_item(OPEN_RECORDINGS_ITEM_ID)  # must not raise into the main loop's callback
    assert harness.opened == ([recordings_dir] if does_folder_exist else [])
    assert [record for record in caplog.records if str(recordings_dir) in record.getMessage()]
    assert harness.quits == []


def test_a_recordings_folder_that_cannot_be_made_is_named_in_a_notice(harness: Harness) -> None:
    recordings_dir = harness.settings.recordings_dir
    harness.make_folder_error = PermissionError(13, "Permission denied", str(recordings_dir))
    harness.resident.start("inactive")
    harness.tray.on_menu_item(OPEN_RECORDINGS_ITEM_ID)
    notice = harness.notifier.shown[-1]
    assert (notice["summary"], notice["body"]) == (
        "Cannot open the recordings folder",
        f"Could not create {recordings_dir}: Permission denied.",
    )
    assert notice["icon"] == ICON_WARNING
    assert notice.get("urgency", Urgency.NORMAL) is Urgency.NORMAL


def test_a_recordings_folder_that_is_there_but_not_private_gets_no_notice(harness: Harness) -> None:
    # A FAT drive refuses the chmod, but the folder opens: that is for the log, not for a notice.
    recordings_dir = harness.settings.recordings_dir
    recordings_dir.mkdir()
    harness.make_folder_error = PermissionError(1, "Operation not permitted", str(recordings_dir))
    harness.resident.start("inactive")
    harness.tray.on_menu_item(OPEN_RECORDINGS_ITEM_ID)
    assert harness.opened == [recordings_dir]
    assert harness.notifier.shown == []


def test_open_the_last_recording_opens_the_status_folder(harness: Harness, tmp_path: Path) -> None:
    folder = tmp_path / "meeting"
    folder.mkdir()
    harness.status = SessionStatus(SessionPhase.RECORDING, "audio", "2026-12-02T09:36:00", str(folder))
    harness.resident.start("inactive")
    assert OPEN_LAST_RECORDING_ITEM_ID in harness.tray.menu_ids[-1]
    harness.tray.on_menu_item(OPEN_LAST_RECORDING_ITEM_ID)
    assert harness.opened == [folder]


@pytest.mark.skipif(IS_ROOT, reason="permissions do not stop root from searching a folder")
def test_a_last_recording_inside_a_folder_that_cannot_be_searched_still_shows_the_idle_icon(
    harness: Harness, tmp_path: Path
) -> None:
    # Python 3.11 to 3.13's Path.is_dir raises PermissionError here instead of answering False.
    unsearchable_parent = tmp_path / "unsearchable"
    folder = unsearchable_parent / "meeting"
    folder.mkdir(parents=True)
    harness.status = SessionStatus(SessionPhase.RECORDING, "audio", "2026-12-02T09:36:00", str(folder))
    unsearchable_parent.chmod(0o000)
    try:
        assert not os.access(folder, os.F_OK)  # the filesystem honours the mode, so the check below is real
        harness.resident.start("inactive")
        refreshed_menu_ids = [item.item_id for item in harness.resident.menu()]  # the host's AboutToShow
        harness.tray.on_menu_item(OPEN_LAST_RECORDING_ITEM_ID)  # a click from a menu built before the change
    finally:
        unsearchable_parent.chmod(0o700)

    assert harness.tray.is_shown()
    assert harness.tray.states[-1] == ICON_IDLE
    assert OPEN_LAST_RECORDING_ITEM_ID not in harness.tray.menu_ids[-1]
    assert OPEN_LAST_RECORDING_ITEM_ID not in refreshed_menu_ids
    assert harness.opened == []


def test_quit_ends_with_exit_zero(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.tray.on_menu_item(QUIT_ITEM_ID)
    assert harness.quits == [0]


def test_a_waiting_transcript_shows_the_working_icon(harness: Harness) -> None:
    harness.transcriptions = [WAITING]
    harness.resident.start("inactive")
    assert harness.tray.states[-1] == ICON_WORKING
    assert harness.tray.status_lines[-1] == "The transcript of 09:36 waits for the call to end"
    assert harness.tray.tooltips[-1] == "duotape: a transcript waits for the call to end"


def test_a_transcript_being_made_shows_the_working_icon(harness: Harness) -> None:
    harness.transcriptions = [MAKING]
    harness.resident.start("inactive")
    assert harness.tray.states[-1] == ICON_WORKING
    assert harness.tray.status_lines[-1] == "Making the transcript of 09:36…"
    assert harness.tray.tooltips[-1] == "duotape: making a transcript…"
    assert START_CONFIGURED_ITEM_ID in harness.tray.menu_ids[-1]


def test_making_wins_over_waiting(harness: Harness) -> None:
    harness.transcriptions = [WAITING, TranscriptionProgress(TranscriptionPhase.MAKING, "10:00")]
    harness.resident.start("inactive")
    assert harness.tray.status_lines[-1] == "Making the transcript of 10:00…"


def test_status_lines_without_a_time(harness: Harness) -> None:
    harness.transcriptions = [TranscriptionProgress(TranscriptionPhase.WAITING, "")]
    harness.resident.start("inactive")
    assert harness.tray.status_lines[-1] == "A transcript waits for the call to end"
    harness.transcriptions = [TranscriptionProgress(TranscriptionPhase.MAKING, "")]
    harness.resident.on_transcriptions_changed()
    assert harness.tray.status_lines[-1] == "Making a transcript…"


def test_a_changed_installation_re_executes_only_when_idle(harness: Harness) -> None:
    harness.does_exec_succeed = True
    harness.resident.start("active")
    assert INSTALLATION_CHECK_INTERVAL_S in harness.scheduler.delays()
    harness.fingerprint = (2, 2)
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    harness.resident.on_session_state("active")
    harness.resident.on_session_state("deactivating")
    assert harness.re_executions == 0
    with pytest.raises(ReExecutedError):
        harness.resident.on_session_state("inactive")
    assert harness.count("tray.show") == 0


def test_a_failed_re_execution_after_a_session_still_shows_the_icon(harness: Harness) -> None:
    harness.resident.start("active")
    harness.fingerprint = (2, 2)
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    harness.resident.on_session_state("inactive")
    assert harness.re_executions == 1
    assert harness.tray.is_shown()
    harness.resident.on_session_state("active")
    harness.resident.on_session_state("inactive")
    assert harness.re_executions == 1


def test_a_changed_installation_while_shown_re_executes(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.fingerprint = (2, 2)
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    assert harness.re_executions == 1


def test_a_removed_launcher_says_so_and_quits(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.fingerprint = None
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    assert (harness.notifier.shown, harness.quits) == ([], [])  # not before a second read agrees
    harness.scheduler.fire(LAUNCHER_GONE_CONFIRM_S)
    assert harness.notifier.shown[-1]["summary"] == "duotape was uninstalled"
    assert harness.notifier.shown[-1]["body"] == "Its tray icon is closing."
    assert harness.quits == [0]


@pytest.mark.parametrize("is_obs_set_up", [False, True], ids=["one-start-mode", "two-start-modes"])
def test_no_click_on_the_icon_starts_a_recording(harness: Harness, is_obs_set_up: bool) -> None:
    # With OBS set up the menu offers a second start mode, which an unknown id must not start either.
    harness.is_obs_set_up = is_obs_set_up
    harness.resident.start("inactive")
    is_video_offered = VIDEO_START_LABEL in harness.tray.menu_labels[-1]
    assert is_video_offered == is_obs_set_up  # the case has the number of start modes its id names
    for unknown_id in (0, 1, 99, 1000):
        harness.tray.on_menu_item(unknown_id)
    assert harness.started == []
    assert harness.quits == []


def test_refresh_menu_serves_the_current_menu(harness: Harness) -> None:
    harness.is_obs_set_up = True
    harness.resident.start("inactive")
    assert harness.tray.refresh_menu is not None
    assert harness.tray.refresh_menu() == harness.resident.menu()
    harness.settings = Settings(recordings_dir=harness.settings.recordings_dir, default_mode="video")
    assert harness.tray.refresh_menu()[2].label == "Start recording (video + audio)"


def test_the_stale_wait_timer_does_nothing_after_the_session_returns(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.resident.on_session_state("active")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    assert harness.notifier.shown == []
    assert harness.quits == []


def test_the_stale_button_timer_does_nothing_after_the_session_returns(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    harness.resident.on_session_state("active")
    assert NO_TRAY_NOTICE_KEY not in harness.notifier.showing
    harness.scheduler.fire(NO_TRAY_BUTTON_WAIT_S)
    assert harness.quits == []


def test_a_pressed_button_after_the_notice_closed_does_nothing(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    notice = harness.notifier.shown[-1]
    harness.tray.on_host_returned()
    notice["on_action"](notice["actions"][0][0])
    assert harness.started == []
    assert harness.quits == []


def test_menu_clicks_while_hidden_do_nothing(harness: Harness) -> None:
    harness.resident.start("active")
    for item_id in (START_CONFIGURED_ITEM_ID, START_OTHER_ITEM_ID, OPEN_RECORDINGS_ITEM_ID, QUIT_ITEM_ID):
        harness.tray.on_menu_item(item_id)
    assert (harness.started, harness.opened, harness.made, harness.quits) == ([], [], [], [])


def test_start_other_with_one_mode_does_nothing(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.tray.on_menu_item(START_OTHER_ITEM_ID)
    assert harness.started == []


def test_the_no_tray_button_uses_the_configured_mode(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.is_obs_set_up = True
    harness.settings = Settings(recordings_dir=harness.settings.recordings_dir, default_mode="video")
    harness.resident.start("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    notice = harness.notifier.shown[-1]
    notice["on_action"](notice["actions"][0][0])
    assert harness.started == ["video"]


def test_the_installation_check_schedules_itself_again(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    assert INSTALLATION_CHECK_INTERVAL_S in harness.scheduler.delays()


def test_an_uninstall_found_while_hidden_still_quits(harness: Harness) -> None:
    harness.resident.start("active")
    harness.fingerprint = None
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    harness.scheduler.fire(LAUNCHER_GONE_CONFIRM_S)
    assert harness.notifier.shown[-1]["summary"] == "duotape was uninstalled"
    assert harness.quits == [0]


def test_a_repeated_non_present_state_redraws_without_a_second_show(harness: Harness) -> None:
    harness.resident.start("inactive")
    harness.resident.on_session_state("inactive")
    harness.resident.on_session_state("failed")
    assert harness.count("tray.show") == 1


def test_a_repeated_present_state_while_hidden_does_nothing(harness: Harness) -> None:
    harness.resident.start("active")
    harness.resident.on_session_state("active")
    harness.resident.on_session_state("deactivating")
    assert harness.count("tray.show") == 0
    assert harness.count("tray.hide") == 0
    assert harness.tray.states == []


def test_a_wait_timer_from_before_a_hand_over_does_nothing_after_the_icon_is_shown_again(tmp_path: Path) -> None:
    harness = Harness(tmp_path, tray_available=False)
    harness.resident.start("inactive")
    harness.resident.on_session_state("active")
    harness.resident.on_session_state("inactive")
    harness.scheduler.fire(TRAY_HOST_WAIT_S)
    assert harness.notifier.shown == []
    assert harness.quits == []


@pytest.mark.parametrize("fingerprint_after_the_gap", [(1, 1), (2, 2)], ids=["same package", "new package"])
def test_a_launcher_missing_for_a_moment_is_taken_for_an_upgrade(
    harness: Harness, fingerprint_after_the_gap: tuple[int, int]
) -> None:
    # pipx upgrade and pipx reinstall remove the launcher for a moment before they write the new one.
    harness.resident.start("inactive")
    harness.fingerprint = None
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    assert harness.scheduler.delays() == [LAUNCHER_GONE_CONFIRM_S]
    harness.fingerprint = fingerprint_after_the_gap
    harness.scheduler.fire(LAUNCHER_GONE_CONFIRM_S)
    assert (harness.notifier.shown, harness.quits) == ([], [])
    assert harness.re_executions == 1
    assert harness.scheduler.delays() == [INSTALLATION_CHECK_INTERVAL_S]


def test_a_launcher_back_during_a_session_re_executes_once_it_ends(harness: Harness) -> None:
    harness.does_exec_succeed = True
    harness.resident.start("active")
    harness.fingerprint = None
    harness.scheduler.fire(INSTALLATION_CHECK_INTERVAL_S)
    harness.fingerprint = (1, 1)
    harness.scheduler.fire(LAUNCHER_GONE_CONFIRM_S)
    assert harness.re_executions == 0
    assert harness.quits == []
    with pytest.raises(ReExecutedError):
        harness.resident.on_session_state("inactive")
    assert harness.count("tray.show") == 0


def make_meeting(recordings_dir: Path, name: str) -> Path:
    """Create a meeting folder with its listening copy; return the folder."""
    folder = recordings_dir / name
    folder.mkdir(parents=True)
    recording_file(folder, LISTENING_COPY_SUFFIX).write_bytes(b"")
    return folder


def recent_submenu(menu: list[MenuItem]) -> MenuItem:
    """Return the "Recent recordings" item of ``menu``."""
    return next(item for item in menu if item.item_id == RECENT_RECORDINGS_ITEM_ID)


def test_the_idle_menu_lists_recent_meetings(harness: Harness) -> None:
    make_meeting(harness.settings.recordings_dir, "2026-12-01_1400_weekly-sync")
    make_meeting(harness.settings.recordings_dir, "2026-12-02_0936_meeting")
    harness.resident.start("inactive")
    menu_ids = harness.tray.menu_ids[-1]
    assert menu_ids.index(RECENT_RECORDINGS_ITEM_ID) == menu_ids.index(OPEN_RECORDINGS_ITEM_ID) - 1
    meetings = recent_submenu(harness.resident.menu()).children
    assert [meeting.label.split(", ")[1] for meeting in meetings] == ["09:36", "14:00 · weekly sync"]


def test_without_meetings_the_idle_menu_has_no_recent_recordings(harness: Harness) -> None:
    harness.resident.start("inactive")
    assert RECENT_RECORDINGS_ITEM_ID not in harness.tray.menu_ids[-1]


def test_play_opens_the_listening_copy(harness: Harness) -> None:
    folder = make_meeting(harness.settings.recordings_dir, "2026-12-02_0936_meeting")
    harness.resident.start("inactive")
    (meeting,) = recent_submenu(harness.resident.menu()).children
    harness.tray.on_menu_item(meeting.item_id + PLAY_ITEM_OFFSET)
    assert harness.opened_files == [recording_file(folder, LISTENING_COPY_SUFFIX)]
    assert harness.opened == []


def test_open_folder_opens_the_meeting_folder(harness: Harness) -> None:
    folder = make_meeting(harness.settings.recordings_dir, "2026-12-02_0936_meeting")
    harness.resident.start("inactive")
    (meeting,) = recent_submenu(harness.resident.menu()).children
    harness.tray.on_menu_item(meeting.item_id + OPEN_MEETING_FOLDER_ITEM_OFFSET)
    assert harness.opened == [folder]
    assert harness.opened_files == []


def test_a_folder_deleted_after_the_menu_was_built_is_not_opened(harness: Harness) -> None:
    folder = make_meeting(harness.settings.recordings_dir, "2026-12-02_0936_meeting")
    harness.resident.start("inactive")
    (meeting,) = recent_submenu(harness.resident.menu()).children
    recording_file(folder, LISTENING_COPY_SUFFIX).unlink()
    folder.rmdir()
    harness.tray.on_menu_item(meeting.item_id + OPEN_MEETING_FOLDER_ITEM_OFFSET)
    assert harness.opened == []


def test_a_click_from_an_older_layout_opens_the_meeting_it_showed(harness: Harness) -> None:
    older = make_meeting(harness.settings.recordings_dir, "2026-12-02_0936_meeting")
    harness.resident.start("inactive")
    (shown_meeting,) = recent_submenu(harness.resident.menu()).children
    make_meeting(harness.settings.recordings_dir, "2026-12-03_1000_meeting")
    harness.resident.menu()  # the host's next AboutToShow rebuilds the menu with the newer meeting first
    harness.tray.on_menu_item(shown_meeting.item_id + OPEN_MEETING_FOLDER_ITEM_OFFSET)
    assert harness.opened == [older]


def test_an_id_not_in_the_menu_opens_nothing(harness: Harness) -> None:
    make_meeting(harness.settings.recordings_dir, "2026-12-02_0936_meeting")
    harness.resident.start("inactive")
    (meeting,) = recent_submenu(harness.resident.menu()).children
    harness.tray.on_menu_item(meeting.item_id + PLAY_ITEM_OFFSET + 100)
    assert (harness.opened, harness.opened_files) == ([], [])


def test_an_unreadable_recordings_folder_leaves_recent_out_and_the_icon_shown(
    harness: Harness, caplog: pytest.LogCaptureFixture
) -> None:
    harness.settings.recordings_dir.parent.mkdir(parents=True, exist_ok=True)
    harness.settings.recordings_dir.write_text("a file where the folder should be")
    with caplog.at_level(logging.WARNING):
        harness.resident.start("inactive")
        harness.resident.menu()  # a second build logs nothing new
    assert harness.tray.is_shown()
    assert harness.tray.states[-1] == ICON_IDLE
    assert RECENT_RECORDINGS_ITEM_ID not in harness.tray.menu_ids[-1]
    assert OPEN_RECORDINGS_ITEM_ID in harness.tray.menu_ids[-1]
    recent_warnings = [record for record in caplog.records if "recent recordings" in record.getMessage()]
    assert len(recent_warnings) == 1
