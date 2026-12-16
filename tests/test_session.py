from __future__ import annotations

import dataclasses
import errno
import json
import logging
import os
import signal
from collections.abc import Callable
from pathlib import Path

import pytest

import duotape.crash_recovery as crash_recovery_module
import duotape.obs_stop as obs_stop_module
import duotape.session as session_module
import duotape.session_discard as session_discard_module
from conftest import act_like_a_fat_drive
from duotape.after_session import run_after_session
from duotape.audio_recorder import FFPROBE_TIMEOUT_S, ME_TRACK, METER_WINDOW_SAMPLES, THEM_TRACK
from duotape.call_guard import GuardAction, SoftCapAutoStop
from duotape.config import Settings
from duotape.crash_recovery import CrashedVideo
from duotape.due_work import DueKind, DueMark
from duotape.listening_copy_job import ListeningCopyJob
from duotape.notifications import Urgency
from duotape.obs_backend import (
    OBS_EXIT_TIMEOUT_S,
    OBS_WINDOW_SETTLE_S,
    POLL_INTERVAL_S,
    RECORDING_STOP_TIMEOUT_S,
    ObsRefusedError,
    ObsScriptState,
    ObsUnavailableError,
)
from duotape.package_data import (
    ICON_APP,
    ICON_IDLE,
    ICON_RECORDING,
    ICON_RECORDING_WARNING,
    ICON_WARNING,
    ICON_WORKING,
)
from duotape.pipewire_graph import PipeWireError, PipeWireGraph, parse_pw_dump
from duotape.runtime_paths import RuntimePaths
from duotape.session import (
    GUARD_NOTIFICATION_KEY,
    RECORDER_EXIT_TIMEOUT_S,
    RECORDER_SETTLE_S,
    STOP_ACTION,
    TRANSCRIPT_FOLLOWS_NOTE,
    SessionSupervisor,
)
from duotape.session_dependencies import SessionRequest, SessionStartError
from duotape.session_jobs import LISTENING_COPY_UNEXPECTED_REASON, SESSION_LOG_HINT
from duotape.session_state import (
    SessionPhase,
    SessionStatus,
    describe_mode,
    describe_recording,
    read_status,
    request_stop_without_transcription,
    write_status,
)
from duotape.systemd_units import SESSION_STOP_TIMEOUT_S, UnitError
from duotape.transcript_text import format_timestamp
from duotape.tray_menu import (
    DISCARD_ITEM_ID,
    OPEN_FOLDER_ITEM_ID,
    STATUS_ITEM_ID,
    STATUS_SEPARATOR_ITEM_ID,
    STOP_AND_SAVE_ITEM_ID,
    STOP_WITHOUT_TRANSCRIPT_ITEM_ID,
)
from fakes import FAKE_RECORDER_LOG_TAIL, FIXED_NOW, make_dependencies

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")
# The supervisor waits for the recorder twice at most: once for the unit's stop signal to work, once after its own.
RECORDER_EXIT_ATTEMPTS = 2
STOP_TIMEOUT_MARGIN_S = 10
# A folder whose files cannot be deleted, and the mode that undoes it.
READ_ONLY_FOLDER_MODE = 0o500
OWNER_ONLY_FOLDER_MODE = 0o700
# How long OBS takes to load in a test of what the start shows meanwhile.
OBS_LOAD_TIME_S = 20
# Saving after a stop can take this long: closing OBS after a stop during its start took 11 s live.
SLOW_SAVE_S = 12
RECORDED_BEFORE_THE_STOP_S = 30


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(recordings_dir=tmp_path / "Recordings")


# The fixture's own words for its default devices (pw_dump_laptop.json), so no test takes them from the code under test.
LAPTOP_MICROPHONE_DESCRIPTION = "Core Ultra 200V Series Processors HD Audio Digital Microphone"
LAPTOP_SPEAKER_DESCRIPTION = "Core Ultra 200V Series Processors HD Audio Speaker"


def graph_without(pw_objects: list[dict], node_names: list[str]) -> PipeWireGraph:
    """Return the graph of ``pw_objects`` with the nodes named ``node_names`` gone, as when a device disconnects.

    Parameters
    ----------
    pw_objects
        The ``pw-dump`` objects of the fixture, such as ``laptop_objects``.
    node_names
        The ``node.name`` of every node to remove.

    Returns
    -------
    PipeWireGraph
        The parsed graph without those nodes.
    """
    return parse_pw_dump(
        [
            pw_object
            for pw_object in pw_objects
            if ((pw_object.get("info") or {}).get("props") or {}).get("node.name") not in node_names
        ]
    )


def make_supervisor(paths, settings, graph, tmp_path, *, mode="audio", transcribe=True, **dependency_options):
    events: list[str] = []
    obs_file = settings.recordings_dir / "2026-11-24_15-00-00_duotape-obs.mp4"
    settings.recordings_dir.mkdir(parents=True, exist_ok=True)
    dependencies = make_dependencies(events, graph, obs_file, **dependency_options)
    request = SessionRequest(mode=mode, language="en", title="Standup", transcribe=transcribe)
    return SessionSupervisor(request, settings, paths, dependencies), events, dependencies


def test_start_audio_only_order(paths, settings, laptop_graph: PipeWireGraph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    assert events[:3] == ["recorder.start", "tray.show", "notify:recording:Recording · audio only"]
    status = read_status(paths.status_file)
    assert status is not None
    assert status.phase is SessionPhase.RECORDING and status.mode == "audio"
    assert Path(status.folder).name == "2026-11-24_1500_standup"


def test_the_status_names_the_devices_as_soon_as_they_are_resolved(
    paths, settings, laptop_graph: PipeWireGraph, tmp_path: Path
) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    statuses_when_the_recorder_starts: list[SessionStatus | None] = []
    make_recorder = dependencies.make_recorder

    def make_recorder_and_look_at_the_status(plan, log_file):
        statuses_when_the_recorder_starts.append(read_status(paths.status_file))
        return make_recorder(plan, log_file)

    dependencies.make_recorder = make_recorder_and_look_at_the_status
    supervisor.start()
    (status,) = statuses_when_the_recorder_starts
    assert status is not None and status.phase is SessionPhase.STARTING
    assert status.microphone == laptop_graph.default_source_name
    assert status.speaker == laptop_graph.default_sink_name
    assert status.microphone_description == LAPTOP_MICROPHONE_DESCRIPTION
    assert status.speaker_description == LAPTOP_SPEAKER_DESCRIPTION


def test_the_status_holds_the_devices_descriptions(
    paths, settings, laptop_graph: PipeWireGraph, tmp_path: Path
) -> None:
    supervisor, _events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None
    assert status.microphone_description == LAPTOP_MICROPHONE_DESCRIPTION
    assert status.speaker_description == LAPTOP_SPEAKER_DESCRIPTION


def test_an_audio_only_start_closes_a_leftover_obs_once_it_is_recording(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # A hidden OBS an earlier video session left open holds a microphone: the call-end guard would take it for a
    # call for the whole session. It is closed after "Recording" is shown, so the audio never waits for it.
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    recording_shown_at = events.index("notify:recording:Recording · audio only")
    assert events.index("obs.close_leftover") > recording_shown_at


def test_a_leftover_obs_that_stays_open_does_not_stop_an_audio_recording(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, leftover_obs_closes=False
    )
    supervisor.start()
    assert "obs.close_leftover" in events
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.RECORDING


def test_a_stop_during_the_start_does_not_wait_for_a_leftover_obs(paths, settings, laptop_graph, tmp_path) -> None:
    # Closing it can take 20 s; a stop already asked for comes first, and the next start closes it.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    make_tray = dependencies.make_tray

    def make_tray_then_get_the_stop_signal(*arguments):
        tray = make_tray(*arguments)
        supervisor._remember_stop_signal(signal.SIGINT, None)
        return tray

    dependencies.make_tray = make_tray_then_get_the_stop_signal
    supervisor.start()
    assert "obs.close_leftover" not in events


# A status write as a start's order test notes it: every field but the start's time, the folder and the write's time.
STATUS_FIELDS_THAT_VARY = ("started_at", "folder", "updated_at")


def note_each_status_and_tray_step(monkeypatch, dependencies, events: list[str]) -> list[dict]:
    """Note in ``events`` each status write (as "status") and each tray redraw, and still make them.

    Returns
    -------
    list[dict]
        Each status written, as its fields but ``STATUS_FIELDS_THAT_VARY``, oldest first; filled as the start runs.
    """
    statuses_written: list[dict] = []

    def write_status_noting_its_contents(path: Path, status: SessionStatus) -> None:
        events.append("status")
        contents = dataclasses.asdict(status)
        for field_name in STATUS_FIELDS_THAT_VARY:
            contents.pop(field_name)
        statuses_written.append(contents)
        write_status(path, status)

    monkeypatch.setattr(session_module, "write_status", write_status_noting_its_contents)
    make_tray = dependencies.make_tray

    def make_tray_noting_its_redraws(*arguments):
        tray = make_tray(*arguments)
        note_each_tray_redraw(monkeypatch, tray, events)
        return tray

    dependencies.make_tray = make_tray_noting_its_redraws
    read_wireplumber_version = dependencies.read_wireplumber_version

    def read_wireplumber_version_noting_the_read():
        events.append("wireplumber-version?")
        return read_wireplumber_version()

    dependencies.read_wireplumber_version = read_wireplumber_version_noting_the_read
    return statuses_written


def status_contents(
    phase: SessionPhase,
    mode: str = "audio",
    devices: tuple[str | None, str | None, str, str] = ("", "", "", ""),
    *,
    is_obs_asked_to_record: bool = False,
) -> dict:
    """Return a status write as ``note_each_status_and_tray_step`` notes it.

    Parameters
    ----------
    phase, mode
        The session's phase and what it records.
    devices
        The microphone's and the speaker's node names, then their descriptions.
    is_obs_asked_to_record
        Whether OBS was asked to record.
    """
    microphone, speaker, microphone_description, speaker_description = devices
    return {
        "phase": phase,
        "mode": mode,
        "microphone": microphone,
        "speaker": speaker,
        "microphone_description": microphone_description,
        "speaker_description": speaker_description,
        "warnings": [],
        "video_note": "",
        "is_discard_requested": False,
        "is_obs_asked_to_record": is_obs_asked_to_record,
        "late_video_file": "",
    }


def test_an_audio_start_takes_its_steps_in_order(
    paths, settings, laptop_graph: PipeWireGraph, tmp_path: Path, monkeypatch
) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    statuses_written = note_each_status_and_tray_step(monkeypatch, dependencies, events)
    supervisor.start()
    assert events == [
        "status",  # the start: no devices yet
        "status",  # the devices, as soon as they are resolved
        "recorder.start",
        "tray.show",
        f"tray.set_state:{ICON_RECORDING}",
        "status",  # recording
        f"tray.set_state:{ICON_RECORDING}",
        "notify:recording:Recording · audio only",
        "obs.close_leftover",
    ]
    laptop_devices = (
        laptop_graph.default_source_name,
        laptop_graph.default_sink_name,
        LAPTOP_MICROPHONE_DESCRIPTION,
        LAPTOP_SPEAKER_DESCRIPTION,
    )
    assert statuses_written == [
        status_contents(SessionPhase.STARTING),
        status_contents(SessionPhase.STARTING, devices=laptop_devices),
        status_contents(SessionPhase.RECORDING, devices=laptop_devices),
    ]


def test_a_video_start_takes_its_steps_in_order(
    paths, settings, bluetooth_music_mode_graph: PipeWireGraph, tmp_path: Path, monkeypatch
) -> None:
    # A headset the recording switches, with an old WirePlumber: the far side's warning is asked for once, after OBS.
    supervisor, events, dependencies = make_supervisor(
        paths, settings, bluetooth_music_mode_graph, tmp_path, mode="video", wireplumber_version=(0, 5, 12)
    )
    statuses_written = note_each_status_and_tray_step(monkeypatch, dependencies, events)
    supervisor.start()
    headset_output = "bluez_output.AA:BB:CC:DD:EE:FF"
    headset_input = "bluez_input.AA:BB:CC:DD:EE:FF"
    assert events == [
        "status",
        "status",
        "recorder.start",
        "tray.show",
        f"tray.set_state:{ICON_RECORDING}",
        "notify:recording:Starting the video…",
        "obs.launch",
        "obs.ready",
        "status",  # OBS is about to be asked to record
        f"obs.start:{headset_output}.monitor|{headset_input}",
        "status",  # video, at once
        "wireplumber-version?",
        "status",  # recording
        f"tray.set_state:{ICON_RECORDING}",
        "notify:recording:Recording · video + audio",
    ]
    headset_devices = (headset_input, headset_output, "Test Headphones", "Test Headphones")
    assert statuses_written == [
        status_contents(SessionPhase.STARTING),
        status_contents(SessionPhase.STARTING, devices=headset_devices),
        status_contents(SessionPhase.STARTING, devices=headset_devices, is_obs_asked_to_record=True),
        status_contents(SessionPhase.STARTING, "video", headset_devices, is_obs_asked_to_record=True),
        status_contents(SessionPhase.RECORDING, "video", headset_devices, is_obs_asked_to_record=True),
    ]


def test_a_video_start_leaves_the_leftover_obs_to_its_launch(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()
    assert "obs.close_leftover" not in events


def test_start_video_records_both(paths, settings, laptop_graph: PipeWireGraph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()
    obs_start = next(event for event in events if event.startswith("obs.start:"))
    assert obs_start == f"obs.start:{laptop_graph.default_sink_name}.monitor|{laptop_graph.default_source_name}"
    status = read_status(paths.status_file)
    assert status is not None and status.mode == "video"


def test_the_status_says_video_as_soon_as_obs_records(paths, settings, laptop_graph, tmp_path: Path) -> None:
    # The after-session step collects a crashed session's video only when the status says video, so the rest of
    # the start (the notification) must not leave a window in which OBS records under an audio status.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    show = dependencies.notifier.show
    modes_when_recording_was_shown: list[str] = []

    def show_reading_the_status_at_recording(key: str, summary: str, body: str, **options: object) -> None:
        if summary == "Recording · video + audio":
            status = read_status(paths.status_file)
            assert status is not None
            modes_when_recording_was_shown.append(status.mode)
        show(key, summary, body, **options)

    dependencies.notifier.show = show_reading_the_status_at_recording
    supervisor.start()
    assert modes_when_recording_was_shown == ["video"]


def test_the_status_says_video_before_wireplumber_is_asked(
    paths, settings, bluetooth_music_mode_graph, tmp_path: Path
) -> None:
    # Asking WirePlumber its version (for a headset that the recording switches) comes after OBS has started and
    # before the "Recording" status; a crash there must find the video status already written.
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, bluetooth_music_mode_graph, tmp_path, mode="video"
    )
    statuses_when_wireplumber_was_asked: list[SessionStatus | None] = []

    def read_version_reading_the_status() -> tuple[int, int, int]:
        statuses_when_wireplumber_was_asked.append(read_status(paths.status_file))
        return (0, 5, 13)

    dependencies.read_wireplumber_version = read_version_reading_the_status
    supervisor.start()
    (status,) = statuses_when_wireplumber_was_asked
    assert status is not None and status.phase is SessionPhase.STARTING and status.mode == "video"


def test_start_video_falls_back_on_obs_unavailable(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", obs_failure="OBS is already open — close it"
    )
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None
    assert status.mode == "audio"
    assert "already open" in status.video_note
    assert "obs.shutdown" in events
    start_notification = dependencies.notifier.shown[-1]
    assert "Video unavailable" in start_notification["body"]


def test_start_video_falls_back_when_disk_is_low(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", free_space_gb=10
    )
    supervisor.start()
    assert "obs.launch" not in events
    status = read_status(paths.status_file)
    assert status is not None and "10 GB" in status.video_note


def test_start_fails_without_tools(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, missing_tools=["ffmpeg"]
    )
    with pytest.raises(SessionStartError, match="ffmpeg"):
        supervisor.start()
    assert "recorder.start" not in events


def test_start_fails_without_default_speaker(paths, settings, laptop_graph, tmp_path: Path) -> None:
    headless_graph = dataclasses.replace(laptop_graph, default_sink_name=None)
    supervisor, _events, _dependencies = make_supervisor(paths, settings, headless_graph, tmp_path)
    with pytest.raises(SessionStartError, match="no default speaker"):
        supervisor.start()
    assert list(settings.recordings_dir.iterdir()) == []


def test_without_tray_the_recording_notification_is_sticky(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, tray_available=False)
    supervisor.start()
    recording_notification = dependencies.notifier.shown[-1]
    assert recording_notification["urgency"] == Urgency.CRITICAL
    assert ("stop", "Stop and save") in recording_notification["actions"]


def test_echo_warning_on_loudspeakers(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    assert "will also pick up the other side" in dependencies.notifier.shown[-1]["body"]


def test_video_stop_ends_obs_before_the_recorder(paths, settings, laptop_graph: PipeWireGraph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()
    events.clear()
    supervisor.stop()
    assert events == [
        "notify:recording:Saving…",
        "obs.stop",
        "obs.shutdown",
        "recorder.interrupt",
        "notify:recording:Saved 00:01",
        "due:listening-copy",
        "due:transcript:en",
        "shutting-down?",
        "listening-copy:.mka:4242",
        "transcribe:.mka:en",
        "tray.hide",
        "catch-up",
    ]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    folder = Path(status.folder)
    assert (folder / f"{folder.name}.mp4").read_bytes() == b"mp4"
    assert (folder / f"{folder.name}.mp4").stat().st_mode & 0o777 == 0o600


def test_a_second_stop_does_nothing(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    supervisor.stop()
    event_count = len(events)
    supervisor.stop()
    assert len(events) == event_count


def test_stop_without_transcription_request(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    request_stop_without_transcription(paths)
    supervisor.stop()
    assert not any(event.startswith("transcribe:") for event in events)


def test_menu_items_request_stop(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    supervisor.on_menu_item(STOP_WITHOUT_TRANSCRIPT_ITEM_ID)
    assert events.count("request_stop") == 1
    assert paths.stop_request_file.exists()
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    assert events.count("request_stop") == 1  # a stop item clicked after the stop began is ignored


def test_a_stop_is_requested_even_when_showing_saving_fails(paths, settings, laptop_graph, tmp_path) -> None:
    # A notification server that fails, or hangs, must not keep the recording going: the stop is asked for first.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def show_that_fails(key: str, summary: str, body: str, **options: object) -> None:
        raise RuntimeError("the notification server went away")

    dependencies.notifier.show = show_that_fails
    with pytest.raises(RuntimeError, match="notification server"):
        supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    assert "request_stop" in events


def test_watchdog_notifies_dead_recorder_once(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=60)
    supervisor.check_health(elapsed_s=65)
    warnings = [event for event in events if event.startswith("notify:warning:audio-recorder-stopped")]
    assert len(warnings) == 1
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == ["audio-recorder-stopped"]


def test_video_session_does_not_count_its_own_obs_as_a_call(paths, settings, laptop_graph, tmp_path: Path) -> None:
    # The laptop snapshot has OBS capturing the mic and nothing playing to the speaker.
    audio_supervisor, _events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    audio_supervisor.start()
    audio_supervisor.check_health(elapsed_s=130)
    audio_status = read_status(paths.status_file)
    assert audio_status is not None and "call-not-routed" in audio_status.warnings

    video_paths = RuntimePaths(tmp_path / "video-runtime")
    video_paths.obs_dir.mkdir(parents=True)
    video_settings = Settings(recordings_dir=tmp_path / "VideoRecordings")
    video_supervisor, _events, _dependencies = make_supervisor(
        video_paths, video_settings, laptop_graph, tmp_path, mode="video"
    )
    video_supervisor.start()
    video_supervisor.check_health(elapsed_s=130)
    video_status = read_status(video_paths.status_file)
    assert video_status is not None and video_status.warnings == []


def test_under_systemd_the_recorder_is_not_signalled_twice(paths, settings, laptop_graph, tmp_path: Path) -> None:
    # systemd sends SIGINT to every process of the unit; a second SIGINT makes ffmpeg abandon its file's trailer.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    dependencies.recorder_gets_stop_signal = True
    supervisor.start()
    dependencies.recorders[0].alive = False  # it already got systemd's SIGINT and finished
    supervisor.stop()
    assert "recorder.interrupt" not in events


def test_under_systemd_a_recorder_that_missed_the_signal_is_interrupted_once(
    paths, settings, laptop_graph, tmp_path: Path
) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    dependencies.recorder_gets_stop_signal = True
    supervisor.start()
    supervisor.stop()
    assert events.count("recorder.interrupt") == 1


def test_watchdog_reports_stale_obs_state(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()
    obs = dependencies.backends[0]
    supervisor.check_health(elapsed_s=30)
    status = read_status(paths.status_file)
    assert status is not None and "video-stopped" not in status.warnings
    assert obs.state is not None
    obs.state = dataclasses.replace(obs.state, written_at=obs.state.written_at - 60)  # OBS died; nobody writes
    supervisor.check_health(elapsed_s=35)
    status = read_status(paths.status_file)
    assert status is not None and "video-stopped" in status.warnings


def recording_notification_body(dependencies) -> str:
    return next(shown["body"] for shown in dependencies.notifier.shown if shown["summary"].startswith("Recording ·"))


def test_an_idle_headset_microphone_on_an_old_wireplumber_is_warned_about(
    paths, settings, bluetooth_music_mode_graph, tmp_path: Path
) -> None:
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, bluetooth_music_mode_graph, tmp_path, wireplumber_version=(0, 5, 12)
    )
    supervisor.start()
    assert "WirePlumber 0.5.12" in recording_notification_body(dependencies)


@pytest.mark.parametrize(
    ("graph_name", "wireplumber_version"),
    [
        ("bluetooth_music_mode_graph", (0, 5, 13)),
        ("bluetooth_graph", (0, 5, 12)),  # the call already holds the headset's microphone: nothing switches
        ("headset_idle_in_call_mode_graph", (0, 5, 12)),  # already in call mode: nothing switches
        ("headset_for_listening_graph", (0, 5, 12)),  # the laptop microphone switches no headset
    ],
)
def test_the_wireplumber_warning_is_given_only_when_a_switch_can_lose_the_far_side(
    paths, settings, tmp_path: Path, request, graph_name: str, wireplumber_version: tuple[int, int, int]
) -> None:
    graph = request.getfixturevalue(graph_name)
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, graph, tmp_path, wireplumber_version=wireplumber_version
    )
    supervisor.start()
    assert "WirePlumber" not in recording_notification_body(dependencies)


def test_a_lost_tray_repeats_the_wireplumber_warning_without_asking_wireplumber_again(
    paths, settings, bluetooth_music_mode_graph, tmp_path: Path
) -> None:
    # The tray-lost callback runs in the main loop; `wireplumber --version` may take up to its timeout there.
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, bluetooth_music_mode_graph, tmp_path, wireplumber_version=(0, 5, 12)
    )
    supervisor.start()
    version_reads: list[str] = []

    def read_version_noting_the_read() -> tuple[int, int, int]:
        version_reads.append("read")
        return (0, 5, 12)

    dependencies.read_wireplumber_version = read_version_noting_the_read
    dependencies.trays[0].on_host_lost()
    assert "WirePlumber 0.5.12" in dependencies.notifier.shown[-1]["body"]
    assert version_reads == []


def test_a_headset_session_records_the_headsets_own_devices(
    paths, settings, bluetooth_music_mode_graph, tmp_path: Path
) -> None:
    # The session has no way left to change the audio setup; WirePlumber switches the headset while it records.
    supervisor, _events, _dependencies = make_supervisor(paths, settings, bluetooth_music_mode_graph, tmp_path)
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.microphone, status.speaker) == ("bluez_input.AA:BB:CC:DD:EE:FF", "bluez_output.AA:BB:CC:DD:EE:FF")


def test_stop_waits_for_the_recorder_through_the_event_pumping_sleep(
    paths, settings, laptop_graph, tmp_path: Path
) -> None:
    supervisor, events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, recorder_exit_delay_s=1.0
    )
    supervisor.start()
    sleeps_before_stop = dependencies.clock.sleep_count
    supervisor.stop()
    assert dependencies.clock.sleep_count > sleeps_before_stop
    assert "recorder.kill" not in events


def test_lost_tray_host_falls_back_to_sticky_notification(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    assert dependencies.notifier.shown[-1]["urgency"] != Urgency.CRITICAL
    dependencies.trays[0].on_host_lost()
    recording_notification = dependencies.notifier.shown[-1]
    assert recording_notification["key"] == "recording"
    assert recording_notification["urgency"] == Urgency.CRITICAL
    assert ("stop", "Stop and save") in recording_notification["actions"]


def test_a_tray_lost_after_a_stop_request_says_saving_not_recording(paths, settings, laptop_graph, tmp_path) -> None:
    # With the tray gone, a sticky "Saving…" is the sign until "Saved" replaces it; "Recording" would say the opposite.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    events.clear()
    dependencies.trays[0].on_host_lost()
    assert events == ["notify:recording:Saving…"]
    assert dependencies.notifier.shown[-1]["urgency"] == Urgency.CRITICAL


def test_a_tray_that_returns_shows_the_recording_with_the_current_time(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    tray = dependencies.trays[0]
    tray.on_host_lost()
    assert "recording" in dependencies.notifier.showing  # the sticky fallback
    # The start itself takes fake time, so the clock is set to 30 s after the recording began.
    dependencies.clock.now_s = supervisor._started_at_s + 30
    tray.on_host_returned()
    assert (tray.states[-1], tray.status_lines[-1]) == (ICON_RECORDING, "Recording 00:30 · audio only")
    assert "recording" not in dependencies.notifier.showing


def test_a_tray_that_returns_during_the_save_shows_saving_not_recording(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    tray = dependencies.trays[0]
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    tray.on_host_lost()
    tray.on_host_returned()
    assert tray.states[-1] == ICON_WORKING
    assert tray.menu_labels[-1] == ["Saving…", "", "Open this meeting's folder"]
    assert dependencies.notifier.shown[-1]["summary"] == "Saving…"
    assert dependencies.notifier.shown[-1]["urgency"] != Urgency.CRITICAL


def test_a_tray_lost_then_stopped_then_returned_shows_saving_not_the_stored_recording(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The guard's auto-stop can fire while the screen is locked: the return must not bring back the red icon.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    tray = dependencies.trays[0]
    tray.on_host_lost()
    supervisor.on_notification_action(STOP_ACTION)
    tray.on_host_returned()
    assert tray.states[-1] == ICON_WORKING
    assert tray.menu_ids[-1] == [STATUS_ITEM_ID, STATUS_SEPARATOR_ITEM_ID, OPEN_FOLDER_ITEM_ID]


def test_a_tray_that_returns_while_the_video_starts_keeps_the_starting_notice(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # "Starting the video…" stops a second key press from stopping the session; closing it would lose that.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    notices_after_the_return: list[dict] = []

    def return_the_tray() -> None:
        dependencies.trays[0].on_host_returned()
        notices_after_the_return.append(dependencies.notifier.showing["recording"])

    run_while_obs_loads(dependencies, return_the_tray)
    supervisor.start()
    assert notices_after_the_return[0]["summary"] == "Starting the video…"
    assert notices_after_the_return[0]["urgency"] != Urgency.CRITICAL


def test_a_tray_that_first_appears_while_the_video_starts_is_drawn(paths, settings, laptop_graph, tmp_path) -> None:
    # Absent at the start, the tray holds its defaults (a red icon, an empty menu) until it is given a state.
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", tray_available=False
    )
    states_after_the_return: list[tuple[str, list[int]]] = []

    def return_the_tray() -> None:
        tray = dependencies.trays[0]
        tray.on_host_returned()
        states_after_the_return.append(
            (tray.status_lines[-1] if tray.states else "", tray.menu_ids[-1] if tray.menu_ids else [])
        )

    run_while_obs_loads(dependencies, return_the_tray)
    supervisor.start()
    status_line, menu_ids = states_after_the_return[0]
    assert status_line.startswith("Recording 00:") and status_line.endswith(" · audio only")
    assert STOP_AND_SAVE_ITEM_ID in menu_ids


def test_a_tray_that_returns_after_the_stop_hid_it_draws_nothing(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    tray = dependencies.trays[0]
    supervisor.stop()
    drawn_before = len(tray.states)
    shown_before = len(dependencies.notifier.shown)
    tray.on_host_returned()
    assert len(tray.states) == drawn_before
    assert len(dependencies.notifier.shown) == shown_before


def test_the_stop_hides_the_tray_even_after_the_tray_went_away(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.trays[0].on_host_lost()
    supervisor.stop()
    assert "tray.hide" in events


def test_once_a_stop_begins_the_menu_has_only_the_status_and_the_folder(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    assert dependencies.trays[0].menu_ids[-1] == [STATUS_ITEM_ID, STATUS_SEPARATOR_ITEM_ID, OPEN_FOLDER_ITEM_ID]


def test_a_stop_item_clicked_after_the_stop_began_changes_nothing(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    supervisor.on_menu_item(STOP_WITHOUT_TRANSCRIPT_ITEM_ID)
    assert not paths.stop_request_file.exists()
    assert events.count("request_stop") == 1


def test_a_health_check_after_a_stop_request_leaves_the_tray_saving(paths, settings, laptop_graph, tmp_path) -> None:
    # The stop sequence begins only once the stop signal is handled; a watchdog tick before that must not draw
    # "Recording" over the saving state.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    supervisor.check_health(elapsed_s=60)
    tray = dependencies.trays[0]
    assert (tray.states[-1], tray.status_lines[-1]) == (ICON_WORKING, "Saving…")


def test_without_a_tray_saving_stays_on_screen_without_a_stop_button(paths, settings, laptop_graph, tmp_path) -> None:
    # The notification is then the only sign until "Saved" replaces it, and the stop it would offer is under way.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, tray_available=False)
    supervisor.start()
    supervisor.stop()
    saving_notice = next(shown for shown in dependencies.notifier.shown if shown["summary"] == "Saving…")
    assert saving_notice["urgency"] == Urgency.CRITICAL
    assert not saving_notice.get("actions")


def test_timer_callbacks_survive_exceptions(paths, settings, laptop_graph, tmp_path: Path) -> None:
    supervisor, _events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)

    def failing_tick() -> None:
        raise KeyError("index")

    assert supervisor.run_timer_tick(failing_tick) is True


def test_a_stale_stop_request_does_not_skip_the_next_transcript(paths, settings, laptop_graph, tmp_path) -> None:
    request_stop_without_transcription(paths)  # left behind by a session that crashed after the request
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    supervisor.stop()
    assert "transcribe:.mka:en" in events


def test_warnings_close_when_the_recording_stops(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=60)
    supervisor.stop()
    assert "notify.close:warning:audio-recorder-stopped" in events


def test_call_end_prompt_is_withdrawn_when_the_call_resumes(paths, settings, laptop_graph, tmp_path) -> None:
    # The laptop snapshot has OBS capturing the mic: with OBS not ignored, it plays the call app here.
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    supervisor._handle_guard(GuardAction.PROMPT_CALL_ENDED)
    supervisor._handle_guard(GuardAction.PROMPT_WITHDRAWN)
    assert events[-1] == "notify.close:guard"


def test_video_start_says_it_is_starting(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()
    starting_index = events.index("notify:recording:Starting the video…")
    assert events.index("recorder.start") < starting_index < events.index("obs.launch")


def test_the_tray_shows_before_the_video_starts(paths, settings, laptop_graph, tmp_path) -> None:
    # From the moment the room's audio records there must be a visible sign, and OBS can take many seconds to start.
    supervisor, events, _dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()
    assert (
        events.index("recorder.start")
        < events.index("tray.show")
        < events.index("notify:recording:Starting the video…")
        < events.index("obs.launch")
    )


def test_without_a_tray_the_video_start_notice_stays_on_screen(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", tray_available=False
    )
    supervisor.start()
    notice = next(shown for shown in dependencies.notifier.shown if shown["summary"] == "Starting the video…")
    assert notice["urgency"] == Urgency.CRITICAL and ("stop", "Stop and save") in notice["actions"]


def test_a_lost_tray_while_obs_starts_brings_back_the_sticky_start_notice(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # GNOME's tray goes away while the screen is locked. While OBS starts, the start notice takes over as the visible
    # sign: a "Recording" notification then would announce a video that has not started.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_loses_the_tray_while_loading(sleep):
        obs = make_obs_backend(sleep)
        wait_until_ready = obs.wait_until_ready

        def lose_the_tray_then_wait_until_ready() -> None:
            dependencies.trays[0].on_host_lost()
            wait_until_ready()

        obs.wait_until_ready = lose_the_tray_then_wait_until_ready
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_loses_the_tray_while_loading
    supervisor.start()
    assert not any(event.startswith("notify:recording:Recording") for event in events[: events.index("obs.ready")])
    assert any(
        shown["summary"] == "Starting the video…" and shown["urgency"] == Urgency.CRITICAL
        for shown in dependencies.notifier.shown
    )
    recording_notification = dependencies.notifier.shown[-1]
    assert recording_notification["summary"] == "Recording · video + audio"
    assert recording_notification["urgency"] == Urgency.CRITICAL


def request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies) -> None:
    """Make the stop signal land right after ffmpeg is launched (so, under systemd, ffmpeg gets it too)."""
    make_recorder = dependencies.make_recorder

    def make_recorder_that_is_stopped_at_once(plan, log_file):
        recorder = make_recorder(plan, log_file)
        start = recorder.start

        def start_then_get_the_stop_signal() -> None:
            start()
            supervisor._remember_stop_signal(signal.SIGINT, None)

        recorder.start = start_then_get_the_stop_signal
        return recorder

    dependencies.make_recorder = make_recorder_that_is_stopped_at_once


def test_a_stop_requested_during_start_does_not_launch_obs(paths, settings, laptop_graph, tmp_path) -> None:
    # A second key press during a slow start stops the unit; the supervisor must not go on to start the video.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)
    assert supervisor.start_or_fail() is False
    assert "obs.launch" not in events
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED


def run_while_obs_loads(dependencies, action: Callable[[], None]) -> None:
    """Make an action happen while OBS loads: once OBS has launched and is ready, before the video would start."""
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_acts_while_loading(sleep):
        obs = make_obs_backend(sleep)
        wait_until_ready = obs.wait_until_ready

        def wait_until_ready_then_act() -> None:
            wait_until_ready()
            action()

        obs.wait_until_ready = wait_until_ready_then_act
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_acts_while_loading


def test_a_stop_requested_while_obs_loads_does_not_start_the_video(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    run_while_obs_loads(dependencies, lambda: supervisor._remember_stop_signal(signal.SIGINT, None))
    supervisor.start()
    assert not any(event.startswith("obs.start:") for event in events)
    assert events.index("obs.ready") < events.index("obs.shutdown")
    status = read_status(paths.status_file)
    assert status is not None and status.mode == "audio"


def recording_notification_summaries(dependencies) -> list[str]:
    return [shown["summary"] for shown in dependencies.notifier.shown if shown["key"] == "recording"]


def test_a_stop_while_obs_loads_goes_straight_to_saving(paths, settings, laptop_graph, tmp_path) -> None:
    # A "Recording · audio only" here would say the room is recorded just after the user asked to stop.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    run_while_obs_loads(dependencies, lambda: supervisor._remember_stop_signal(signal.SIGINT, None))
    supervisor.start()
    supervisor.stop()
    assert recording_notification_summaries(dependencies)[:2] == ["Starting the video…", "Saving…"]


def test_a_tray_stop_while_obs_loads_saves_the_audio_and_says_saving_at_once(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # Under systemd the stop reaches the audio recorder at once, and OBS never records: from the click on, nothing
    # records the room, so the tray must say "Saving…" while OBS loads and closes, and never "Recording" again.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    tray_line_counts_at_the_click: list[int] = []
    tray_lines_right_after_the_click: list[str] = []

    def click_stop_and_save() -> None:
        tray = dependencies.trays[0]
        tray_line_counts_at_the_click.append(len(tray.status_lines))
        supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
        tray_lines_right_after_the_click.append(tray.status_lines[-1])

    run_while_obs_loads(dependencies, click_stop_and_save)
    supervisor.start()
    supervisor.stop()
    assert "request_stop" in events and "obs.shutdown" in events
    assert tray_lines_right_after_the_click == ["Saving…"]
    (tray_line_count_at_the_click,) = tray_line_counts_at_the_click
    tray_lines_after_the_click = dependencies.trays[0].status_lines[tray_line_count_at_the_click:]
    assert not any(line.startswith("Recording") for line in tray_lines_after_the_click)
    assert not any(event.startswith("notify:recording:Recording") for event in events)
    assert final_notification(dependencies)["summary"].startswith("Saved")


def test_a_stop_by_key_while_obs_loads_shows_saving_before_obs_closes(paths, settings, laptop_graph, tmp_path) -> None:
    # The key stops the unit, and the start sees that once OBS has loaded. From then on the tray says "Saving…"
    # while OBS closes, and the end of the start must not draw "Recording" again.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    tray_line_counts_at_the_stop: list[int] = []

    def get_the_stop_signal() -> None:
        tray_line_counts_at_the_stop.append(len(dependencies.trays[0].status_lines))
        supervisor._remember_stop_signal(signal.SIGINT, None)

    run_while_obs_loads(dependencies, get_the_stop_signal)
    supervisor.start()
    tray = dependencies.trays[0]
    assert events.index("notify:recording:Saving…") < events.index("obs.shutdown")
    assert (tray.states[-1], tray.status_lines[-1]) == (ICON_WORKING, "Saving…")
    (tray_line_count_at_the_stop,) = tray_line_counts_at_the_stop
    assert not any(line.startswith("Recording") for line in tray.status_lines[tray_line_count_at_the_stop:])


def test_a_stop_by_key_while_obs_fails_to_load_shows_saving_before_obs_closes(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # OBS's load can end in a timeout rather than a ready OBS; the start then first sees the stop while it gives the
    # video up, and closing OBS still takes seconds, so "Recording" must not stay in the tray meanwhile.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_fails_to_load_after_the_stop(sleep):
        obs = make_obs_backend(sleep)

        def get_the_stop_signal_then_time_out() -> None:
            supervisor._remember_stop_signal(signal.SIGINT, None)
            raise ObsUnavailableError("OBS did not load its control script in time")

        obs.wait_until_ready = get_the_stop_signal_then_time_out
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_fails_to_load_after_the_stop
    supervisor.start()
    tray = dependencies.trays[0]
    assert events.index("notify:recording:Saving…") < events.index("obs.shutdown")
    assert (tray.states[-1], tray.status_lines[-1]) == (ICON_WORKING, "Saving…")


def test_a_stop_by_key_while_obs_loads_shows_saving_before_obs_is_ready(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The key only sets a flag, and under systemd it has already stopped the audio recorder. OBS's ready wait can
    # last 20 s, so its first poll after the stop must turn the tray and the notice to "Saving…".
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    make_obs_backend = dependencies.make_obs_backend
    tray_states_when_obs_was_ready: list[tuple[str, str]] = []

    def make_obs_backend_that_polls_while_loading(sleep):
        obs = make_obs_backend(sleep)

        def get_the_stop_signal_then_poll_until_ready() -> None:
            supervisor._remember_stop_signal(signal.SIGINT, None)
            obs.sleep(POLL_INTERVAL_S)
            tray = dependencies.trays[0]
            tray_states_when_obs_was_ready.append((tray.states[-1], tray.status_lines[-1]))
            events.append("obs.ready")

        obs.wait_until_ready = get_the_stop_signal_then_poll_until_ready
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_polls_while_loading
    supervisor.start()
    assert events.index("notify:recording:Saving…") < events.index("obs.ready")
    assert tray_states_when_obs_was_ready == [(ICON_WORKING, "Saving…")]


def test_a_stop_by_key_while_an_audio_start_closes_a_leftover_obs_shows_saving_before_the_close_ends(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # Closing the OBS an earlier session left open can take about 20 s after "Recording" is shown. A key press then
    # has already stopped the audio recorder, so the close's polls must turn the tray and the notice to "Saving…".
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    make_obs_backend = dependencies.make_obs_backend
    tray_states_when_the_close_ended: list[tuple[str, str]] = []

    def make_obs_backend_whose_leftover_close_polls(sleep):
        obs = make_obs_backend(sleep)

        def get_the_stop_signal_then_poll_until_closed() -> bool:
            supervisor._remember_stop_signal(signal.SIGINT, None)
            obs.sleep(POLL_INTERVAL_S)
            tray = dependencies.trays[0]
            tray_states_when_the_close_ended.append((tray.states[-1], tray.status_lines[-1]))
            events.append("obs.close_leftover")
            return True

        obs.close_leftover = get_the_stop_signal_then_poll_until_closed
        return obs

    dependencies.make_obs_backend = make_obs_backend_whose_leftover_close_polls
    supervisor.start()
    assert events.index("notify:recording:Saving…") < events.index("obs.close_leftover")
    assert tray_states_when_the_close_ended == [(ICON_WORKING, "Saving…")]


def test_a_start_error_after_a_stop_by_key_still_ends_on_recording_did_not_start(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # A failed start closes OBS through the same polling sleep. Once the start has given up, a stop it had not yet
    # shown must not cover "Recording did not start" with "Saving…".
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_breaks_after_the_stop(sleep):
        obs = make_obs_backend(sleep)
        shutdown = obs.shutdown

        def get_the_stop_signal_then_break() -> None:
            supervisor._remember_stop_signal(signal.SIGINT, None)
            raise RuntimeError("a bug in OBS's ready wait")

        def poll_then_shut_down() -> bool:
            obs.sleep(POLL_INTERVAL_S)
            return shutdown()

        obs.wait_until_ready = get_the_stop_signal_then_break
        obs.shutdown = poll_then_shut_down
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_breaks_after_the_stop
    assert supervisor.start_or_fail() is False
    assert recording_notification_summaries(dependencies)[-1] == "Recording did not start"


def test_a_tray_stop_while_obs_loads_shows_saving_once(paths, settings, laptop_graph, tmp_path) -> None:
    # The click, the start seeing the stop and the stop sequence each ask for the saving state; a second banner
    # would add nothing.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    run_while_obs_loads(dependencies, lambda: supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID))
    supervisor.start()
    supervisor.stop()
    assert recording_notification_summaries(dependencies).count("Saving…") == 1
    assert dependencies.trays[0].status_lines.count("Saving…") == 1


def test_without_a_tray_a_stop_during_the_video_start_replaces_the_notice(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The sticky "Starting the video…" must give way to "Saving…", and never be left on screen.
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", tray_available=False
    )
    run_while_obs_loads(dependencies, lambda: supervisor.on_notification_action(STOP_ACTION))
    supervisor.start()
    supervisor.stop()
    assert recording_notification_summaries(dependencies)[1] == "Saving…"


def test_a_tray_lost_after_a_stop_while_obs_loads_says_saving_at_once(paths, settings, laptop_graph, tmp_path) -> None:
    # Beside a tray, "Starting the video…" may have expired, and the stop waits for OBS to close before it begins.
    # With the tray gone, a sticky "Saving…" takes its place before OBS is closed, until "Saved" replaces it.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")

    def get_the_stop_signal_then_lose_the_tray() -> None:
        supervisor._remember_stop_signal(signal.SIGINT, None)
        dependencies.trays[0].on_host_lost()

    run_while_obs_loads(dependencies, get_the_stop_signal_then_lose_the_tray)
    supervisor.start()
    assert events.index("notify:recording:Saving…") < events.index("obs.shutdown")
    supervisor.stop()
    (saving_notice,) = [shown for shown in dependencies.notifier.shown if shown["summary"] == "Saving…"]
    assert saving_notice["urgency"] == Urgency.CRITICAL and not saving_notice.get("actions")
    assert not any(event.startswith("notify:recording:Recording") for event in events)


def test_the_tray_clock_keeps_the_time_obs_took_to_start(paths, settings, laptop_graph, tmp_path) -> None:
    # The audio records while OBS starts, so the clock must not go back to 00:00 when the video begins.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    run_while_obs_loads(dependencies, lambda: dependencies.clock.sleep(OBS_LOAD_TIME_S))
    supervisor.start()
    elapsed_at_the_end_of_the_start = format_timestamp(RECORDER_SETTLE_S + OBS_LOAD_TIME_S)
    assert dependencies.trays[0].status_lines[-1] == f"Recording {elapsed_at_the_end_of_the_start} · video + audio"


def test_saved_counts_the_recording_up_to_the_stop_not_the_save(paths, settings, laptop_graph, tmp_path) -> None:
    # "Saved mm:ss" is the length recorded. Saving can take seconds after the stop, and that time is not recorded.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    dependencies.clock.sleep(RECORDED_BEFORE_THE_STOP_S)
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    dependencies.clock.sleep(SLOW_SAVE_S)
    supervisor.stop()
    recorded_s = RECORDER_SETTLE_S + RECORDED_BEFORE_THE_STOP_S
    assert final_notification(dependencies)["summary"] == f"Saved {format_timestamp(recorded_s)}"


def test_a_stop_signal_asks_for_the_stop_and_ends_the_recorded_time(paths, settings, laptop_graph, tmp_path) -> None:
    # The main loop's signal sources and the handler before them both report a stop signal through this.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()
    dependencies.clock.sleep(RECORDED_BEFORE_THE_STOP_S)
    assert not supervisor.is_stop_requested
    supervisor.note_a_stop_signal()
    assert supervisor.is_stop_requested
    dependencies.clock.sleep(SLOW_SAVE_S)
    supervisor.stop()
    recorded_s = RECORDER_SETTLE_S + RECORDED_BEFORE_THE_STOP_S
    assert final_notification(dependencies)["summary"] == f"Saved {format_timestamp(recorded_s)}"


def test_saved_after_a_key_stop_while_obs_loads_leaves_out_the_time_obs_takes_to_close(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # Live, a key stop 3 s into a video start saved 1.3 s of audio and said "Saved 00:14": OBS took 11 s to close.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    clock_at_the_stop_s: list[float] = []

    def get_the_stop_signal_then_close_obs_slowly() -> None:
        clock_at_the_stop_s.append(dependencies.clock.now_s)
        supervisor._remember_stop_signal(signal.SIGINT, None)
        dependencies.clock.sleep(SLOW_SAVE_S)

    run_while_obs_loads(dependencies, get_the_stop_signal_then_close_obs_slowly)
    supervisor.start()
    supervisor.stop()
    (recorded_s,) = clock_at_the_stop_s
    assert final_notification(dependencies)["summary"] == f"Saved {format_timestamp(recorded_s)}"


def test_stop_continues_after_obs_shutdown_raises(paths, settings, laptop_graph, tmp_path) -> None:
    # One failing step used to abort the rest: no "Saved", no transcript, and the video left in the recordings root.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()

    def failing_shutdown() -> bool:
        raise RuntimeError("the OBS unit vanished")

    dependencies.backends[0].shutdown = failing_shutdown
    events.clear()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    folder = Path(status.folder)
    assert (folder / f"{folder.name}.mp4").exists()
    assert "transcribe:.mka:en" in events
    assert "tray.hide" in events


def test_stop_continues_after_the_audio_step_raises(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor.start()

    def failing_interrupt() -> None:
        raise RuntimeError("the recorder process vanished")

    dependencies.recorders[0].interrupt = failing_interrupt
    events.clear()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert "transcribe:.mka:en" in events
    assert "tray.hide" in events


def test_the_video_is_in_the_meeting_folder_before_obs_is_closed(paths, settings, laptop_graph, tmp_path) -> None:
    # Closing OBS can fail or hang; the video must already be collected by then.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None
    folder = Path(status.folder)
    video_file = folder / f"{folder.name}.mp4"
    obs = dependencies.backends[0]
    shutdown = obs.shutdown
    was_video_collected_at_shutdown: list[bool] = []

    def shutdown_noting_the_video() -> bool:
        was_video_collected_at_shutdown.append(video_file.exists())
        return shutdown()

    obs.shutdown = shutdown_noting_the_video
    supervisor.stop()
    assert was_video_collected_at_shutdown == [True]


def test_the_unit_stop_timeout_covers_the_stop_steps_own_timeouts() -> None:
    # systemd kills the supervisor once its stop sequence outlasts the unit's stop timeout. The steps' own timeouts
    # summed to 96 s against a unit timeout of 60 s. (A systemctl that hangs on top of them is not covered: each call
    # has a 15 s timeout of its own, and a user manager in that state has worse problems.)
    slowest_stop_s = (
        RECORDING_STOP_TIMEOUT_S
        + OBS_WINDOW_SETTLE_S
        + OBS_EXIT_TIMEOUT_S
        + RECORDER_EXIT_ATTEMPTS * RECORDER_EXIT_TIMEOUT_S
        + FFPROBE_TIMEOUT_S
    )
    assert slowest_stop_s + STOP_TIMEOUT_MARGIN_S <= SESSION_STOP_TIMEOUT_S


def started_session(paths, settings, graph, tmp_path, **options):
    """Start a session and return it with its dependencies and its meeting folder."""
    supervisor, events, dependencies = make_supervisor(paths, settings, graph, tmp_path, **options)
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None
    return supervisor, events, dependencies, Path(status.folder)


def final_notification(dependencies) -> dict:
    return [shown for shown in dependencies.notifier.shown if shown["key"] == "recording"][-1]


def test_a_session_without_an_audio_file_ends_failed(paths, settings, laptop_graph, tmp_path) -> None:
    # ffmpeg died before it created the file. The session used to end with "Saved 60:00" and the phase "saved".
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED
    notification = final_notification(dependencies)
    assert notification["summary"] == "Recording failed: no audio was saved"
    assert notification["urgency"] == Urgency.CRITICAL
    assert not any(event.startswith("transcribe:") for event in events)


def test_an_unreadable_audio_file_ends_failed(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: 0
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED
    assert not any(event.startswith("transcribe:") for event in events)


def test_a_failed_stop_step_is_reported_with_the_saved_notification(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")

    def failing_shutdown() -> bool:
        raise RuntimeError("the OBS unit vanished")

    dependencies.backends[0].shutdown = failing_shutdown
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert notification["urgency"] == Urgency.CRITICAL
    assert "the video" in notification["body"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert any("the video" in problem for problem in status.warnings)


def test_an_obs_that_may_still_be_recording_is_said_to_be(paths, settings, laptop_graph, tmp_path) -> None:
    # OBS neither confirmed the stop nor exited, and it is never killed: it may still be recording the screen and the
    # room. This used to end as "OBS is still open ... close it when convenient", at normal urgency.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    obs = dependencies.backends[0]
    obs.stop_recording = lambda: None
    obs.shutdown = lambda: False
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["urgency"] == Urgency.CRITICAL
    assert notification["body"].splitlines()[0] == "OBS may still be recording. Close it now."


def test_an_obs_left_open_after_a_confirmed_stop_is_a_problem(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.backends[0].shutdown = lambda: False
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert "OBS could not be closed. Close it yourself, or duotape closes it at the next start." in notification["body"]
    assert "may still be recording" not in notification["body"]


def test_a_missing_video_file_says_where_to_look(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    obs = dependencies.backends[0]
    obs.stop_recording = lambda: None
    assert obs.state is not None
    obs.state = dataclasses.replace(obs.state, recording=False)  # OBS confirmed the stop but named no file
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert str(settings.recordings_dir) in notification["body"]
    assert "may still be recording" not in notification["body"]


# What the end carries of a recorder that had stopped, and was still stopped when the recording ended.
CARRIED_RECORDER_STOPPED_SENTENCE = "Not resolved when the recording ended: Audio recorder stopped."


def test_an_obs_that_may_still_be_recording_is_said_before_the_problems_carried_from_the_recording(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # "OBS may still be recording" goes ahead of every other problem, those found before the video step included; the
    # rest keep the order they were found in.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    recorder = dependencies.recorders[0]
    recorder.alive = False
    recorder.exit_code = 1
    supervisor.check_health(elapsed_s=60)
    obs = dependencies.backends[0]
    obs.stop_recording = lambda: None
    obs.shutdown = lambda: False
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None
    no_video_sentence = f"No video file was found; look in {settings.recordings_dir}."
    assert status.warnings[:3] == [OBS_MAY_BE_RECORDING_SENTENCE, CARRIED_RECORDER_STOPPED_SENTENCE, no_video_sentence]


def test_a_video_step_that_raises_keeps_the_video_it_collected(paths, settings, laptop_graph, tmp_path) -> None:
    # OBS's close raises after the video was moved into the meeting folder: the video is still the recording, so an end
    # without the audio file is a save, transcribed from the video.
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    (folder / f"{folder.name}.mka").unlink()

    def failing_shutdown() -> bool:
        raise RuntimeError("the OBS unit vanished")

    dependencies.backends[0].shutdown = failing_shutdown
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert meeting_video_of(folder).read_bytes() == b"mp4"
    assert "transcribe:.mp4:en" in events


def test_a_video_step_that_raises_keeps_the_problems_it_found_first(paths, settings, laptop_graph, tmp_path) -> None:
    # OBS confirmed the stop but named no file, then its close raises: the missing video is still said, before the
    # failed step.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    obs = dependencies.backends[0]
    obs.stop_recording = lambda: None
    assert obs.state is not None
    obs.state = dataclasses.replace(obs.state, recording=False)

    def failing_shutdown() -> bool:
        raise RuntimeError("the OBS unit vanished")

    obs.shutdown = failing_shutdown
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    no_video_sentence = f"No video file was found; look in {settings.recordings_dir}."
    assert status.warnings == [no_video_sentence, f"Stopping the video failed; {SESSION_LOG_HINT}."]


def test_a_wrong_track_count_is_reported_with_the_saved_notification(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: 1
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert "1 of 2 tracks" in notification["body"]
    assert "transcribe:.mka:en" in events


def test_a_stop_starts_the_listening_copy_after_saved_and_before_the_transcript(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.stop()
    saved_at = events.index("notify:recording:Saved 00:01")
    assert saved_at < events.index("listening-copy:.mka:4242") < events.index("transcribe:.mka:en")


def test_saved_is_handed_to_the_listening_copy_unit_with_its_id(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.stop()
    assert "listening-copy:.mka:4242" in events
    job = dependencies.listening_copy_jobs[0]
    final = final_notification(dependencies)
    assert job.saved_notice is not None
    assert (job.saved_notice.summary, job.saved_notice.body) == (final["summary"], final["body"])
    assert (job.saved_notice.icon, job.saved_notice.urgency) == (ICON_APP, Urgency.NORMAL)
    assert job.recording == folder / f"{folder.name}.mka" and job.folder == folder


def test_a_save_with_problems_hands_the_warning_icon_and_critical_urgency_to_the_unit(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: 1
    supervisor.stop()
    notice = dependencies.listening_copy_jobs[0].saved_notice
    assert notice is not None
    assert (notice.icon, notice.urgency) == (ICON_WARNING, Urgency.CRITICAL)
    assert notice.summary.endswith("with problems")


def test_a_failed_recording_starts_no_listening_copy_unit(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    assert final_notification(dependencies)["summary"] == "Recording failed: no audio was saved"
    assert not any(event.startswith("listening-copy:") for event in events)
    assert dependencies.listening_copy_jobs == []


def test_a_stop_without_transcript_still_makes_the_copy(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    request_stop_without_transcription(paths)
    supervisor.stop()
    assert "listening-copy:.mka:4242" in events
    assert not any(event.startswith("transcribe:") for event in events)


def test_a_one_track_recording_gets_open_folder_without_a_copy(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: 1
    supervisor.stop()
    assert "listening-copy:none:4242" in events
    job = dependencies.listening_copy_jobs[0]
    assert job.recording is None and job.folder == folder


def test_a_video_only_session_gets_open_folder_without_a_copy(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    assert "listening-copy:none:4242" in events
    assert dependencies.listening_copy_jobs[0].recording is None
    assert "transcribe:.mp4:en" in events


def test_no_copy_when_the_audio_file_cannot_be_read(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: 0
    supervisor.stop()
    assert not any(event.startswith("listening-copy:") for event in events)


def test_no_copy_for_a_file_with_three_tracks(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: 3
    supervisor.stop()
    assert "listening-copy:none:4242" in events
    assert "3 of 2 tracks" in final_notification(dependencies)["body"]
    assert "transcribe:.mka:en" in events


def test_no_copy_when_the_track_count_cannot_be_read(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def fail_to_probe(_recording: Path) -> int:
        raise OSError(5, "Input/output error")

    dependencies.probe_audio_stream_count = fail_to_probe
    supervisor.stop()
    assert not any(event.startswith("listening-copy:") for event in events)
    assert "Stopping the audio file failed" in final_notification(dependencies)["body"]


def test_an_unexpected_copy_launch_failure_still_starts_the_transcript(paths, settings, laptop_graph, tmp_path) -> None:
    # The copy is a convenience; it must never cost the transcription that comes after it.
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)

    def fail_unexpectedly(job: ListeningCopyJob) -> None:
        raise ValueError(f"a bug that names {job.folder}")

    dependencies.launch_listening_copy = fail_unexpectedly
    supervisor.stop()
    notice = next(shown for shown in dependencies.notifier.shown if shown["key"] == "listening-copy")
    assert notice["summary"] == "No listening copy" and notice["urgency"] == Urgency.NORMAL
    assert notice["body"] == LISTENING_COPY_UNEXPECTED_REASON
    assert folder.name not in notice["body"]
    assert events.index("notify:listening-copy:No listening copy") < events.index("transcribe:.mka:en")
    assert "tray.hide" in events


@pytest.mark.parametrize(
    ("failure", "expected_body"),
    [
        (UnitError("no"), "no"),
        (OSError(28, "No space left on device", "/private/meeting/job.json"), "No space left on device"),
        (OSError("bare"), "the job could not be prepared"),
    ],
)
def test_a_copy_that_cannot_start_is_said_without_alarm(
    paths, settings, laptop_graph, tmp_path, failure, expected_body
) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def failing_launch(_job: ListeningCopyJob) -> None:
        raise failure

    dependencies.launch_listening_copy = failing_launch
    supervisor.stop()
    notice = next(shown for shown in dependencies.notifier.shown if shown["key"] == "listening-copy")
    assert notice["summary"] == "No listening copy" and notice["urgency"] == Urgency.NORMAL
    assert notice["body"] == expected_body
    assert "/private" not in notice["body"]
    assert "transcribe:.mka:en" in events


def test_a_unit_that_fails_to_start_for_a_save_without_a_copy_is_logged_not_shown(
    paths, settings, laptop_graph, tmp_path, caplog
) -> None:
    # No copy was due (one track), so "No listening copy" would announce something that was never promised.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: 1

    def failing_launch(_job: ListeningCopyJob) -> None:
        raise UnitError("the unit would not start")

    dependencies.launch_listening_copy = failing_launch
    with caplog.at_level(logging.WARNING):
        supervisor.stop()
    assert not any(shown["key"] == "listening-copy" for shown in dependencies.notifier.shown)
    assert "the unit would not start" in caplog.text
    assert "transcribe:.mka:en" in events


def test_a_recorder_that_had_to_be_killed_is_a_problem(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, recorder_exit_delay_s=3600.0
    )
    supervisor.stop()
    assert "recorder.kill" in events
    assert "had to be killed" in final_notification(dependencies)["body"]


def test_a_stop_problem_is_logged_as_well_as_shown(paths, settings, laptop_graph, tmp_path, caplog) -> None:
    supervisor, _events, dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, recorder_exit_delay_s=3600.0
    )
    with caplog.at_level(logging.WARNING):
        supervisor.stop()
    assert "had to be killed" in final_notification(dependencies)["body"]
    assert "had to be killed" in caplog.text


def test_the_reason_a_unit_did_not_start_is_logged_before_it_is_shown(
    paths, settings, laptop_graph, tmp_path, caplog
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def refuse_listening_copy(_job: ListeningCopyJob) -> None:
        raise UnitError("copy unit refused")

    def refuse_transcription(_recording: Path, _language: str) -> None:
        raise UnitError("transcription unit refused")

    dependencies.launch_listening_copy = refuse_listening_copy
    dependencies.launch_transcription = refuse_transcription
    with caplog.at_level(logging.WARNING):
        supervisor.stop()
    assert "the listening copy did not start: copy unit refused" in caplog.text
    assert "the transcription did not start: transcription unit refused" in caplog.text


def test_a_recorder_that_had_already_failed_is_a_problem(paths, settings, laptop_graph, tmp_path) -> None:
    # The watchdog's warning is closed when the session stops, so the last notification has to carry the news.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    recorder = dependencies.recorders[0]
    recorder.alive = False
    recorder.exit_code = 1
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert "stopped early" in notification["body"]


def test_the_video_is_transcribed_when_the_audio_file_is_missing(paths, settings, laptop_graph, tmp_path) -> None:
    # The video carries its own microphone and far-side tracks, which is what the second recorder is for.
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert final_notification(dependencies)["summary"] == "Saved 00:01, with problems"
    assert "transcribe:.mp4:en" in events


def test_a_clean_stop_reports_no_problems(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01"
    assert notification["body"].splitlines() == [TRANSCRIPT_FOLLOWS_NOTE, str(folder)]
    assert notification.get("urgency", Urgency.NORMAL) == Urgency.NORMAL
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == []


def test_warnings_active_at_the_stop_are_in_the_last_notification(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=60)
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert "Audio recorder stopped" in notification["body"]


def test_a_start_failure_before_the_folder_marks_the_status_failed(paths, settings, laptop_graph, tmp_path) -> None:
    # The command line marks the session as starting before the unit exists. A start that fails before the supervisor
    # has a status of its own must replace that mark, or the after-session step reports the failure a second time.
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "audio", "2026-11-24T15:00:00", ""))
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, missing_tools=["ffmpeg"]
    )
    assert supervisor.start_or_fail() is False
    assert "notify:recording:Recording did not start" in events
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_an_unexpected_start_error_is_reported_and_cleaned_up(paths, settings, laptop_graph, tmp_path) -> None:
    # Any error that is not a SessionStartError used to end the supervisor with a traceback: no notification, and an
    # OBS that had already been launched in its own unit was left open.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_with_a_bug(sleep):
        obs = make_obs_backend(sleep)

        def start_recording_with_a_bug(desktop_device: str, mic_device: str) -> None:
            raise KeyError("an unexpected key in OBS's state")

        obs.start_recording = start_recording_with_a_bug
        return obs

    dependencies.make_obs_backend = make_obs_backend_with_a_bug
    assert supervisor.start_or_fail() is False
    start_failure = [shown for shown in dependencies.notifier.shown if shown["summary"] == "Recording did not start"]
    assert len(start_failure) == 1 and start_failure[0]["urgency"] == Urgency.CRITICAL
    assert "KeyError" in start_failure[0]["body"]
    assert "obs.shutdown" in events
    assert "recorder.interrupt" in events
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_a_video_fallback_leaves_no_obs_for_the_stop_to_close(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", obs_failure="OBS is already open — close it"
    )
    supervisor.start()
    events.clear()
    supervisor.stop()
    assert "obs.stop" not in events and "obs.shutdown" not in events


def test_start_fails_when_the_recorder_exits_at_once(paths, settings, laptop_graph, tmp_path) -> None:
    # An ffmpeg that cannot open its device exits within a moment. The session used to announce "Recording" anyway.
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, recorder_survives_start=False
    )
    with pytest.raises(SessionStartError, match=FAKE_RECORDER_LOG_TAIL):
        supervisor.start()
    assert not any(event.startswith("notify:recording:Recording") for event in events)


def test_start_fails_before_the_video_when_the_recorder_exits_at_once(paths, settings, laptop_graph, tmp_path) -> None:
    # The wait right after ffmpeg is launched is what catches this; without it OBS would be launched first, and the
    # failure would only surface half a minute later.
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", recorder_survives_start=False
    )
    with pytest.raises(SessionStartError, match=FAKE_RECORDER_LOG_TAIL):
        supervisor.start()
    assert "obs.launch" not in events


def test_an_early_stop_request_is_not_taken_for_a_dead_recorder(paths, settings, laptop_graph, tmp_path) -> None:
    # Under systemd a stop during the first second also stops ffmpeg; that is the stop working, not a failed start.
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, recorder_survives_start=False
    )
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)
    assert supervisor.start_or_fail() is False
    assert [shown["summary"] for shown in dependencies.notifier.shown] == ["Recording cancelled"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED


def test_a_stop_while_the_recorder_settles_cancels_the_session_and_keeps_no_file(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # A stop inside ffmpeg's first second used to end as "Saved 00:01", with a file of a second of room sound.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)
    assert supervisor.start_or_fail() is False
    assert not dependencies.recorders[0].is_alive()
    assert "tray.show" not in events
    assert [shown["summary"] for shown in dependencies.notifier.shown] == ["Recording cancelled"]
    assert "nothing was saved" in dependencies.notifier.shown[-1]["body"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED
    assert status.folder == ""
    assert list(settings.recordings_dir.iterdir()) == []


def test_a_stop_ends_the_recorders_settle_wait_at_once(paths, settings, laptop_graph, tmp_path) -> None:
    # Every moment of that wait is the room's sound going into a file that the cancel then deletes.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)
    supervisor.start_or_fail()
    assert dependencies.monotonic() < RECORDER_SETTLE_S


def test_a_recorder_launched_after_the_units_stop_signal_is_stopped_by_the_cancel(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # Under systemd the unit's stop signal reaches only the processes that exist when it is sent; an ffmpeg launched
    # a moment later would record on.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    dependencies.recorder_gets_stop_signal = True
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)
    assert supervisor.start_or_fail() is False
    assert events.count("recorder.interrupt") == 1
    assert not dependencies.recorders[0].is_alive()
    assert list(settings.recordings_dir.iterdir()) == []


def test_a_recorder_that_ignores_the_cancel_is_killed(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, recorder_exit_delay_s=RECORDER_EXIT_TIMEOUT_S * 3
    )
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)
    assert supervisor.start_or_fail() is False
    assert "recorder.kill" in events
    assert not dependencies.recorders[0].is_alive()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED


def test_a_cancelled_recording_that_cannot_be_deleted_keeps_its_folder_in_the_status(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    make_recorder = dependencies.make_recorder

    def make_recorder_whose_folder_is_locked_before_the_stop(plan, log_file):
        recorder = make_recorder(plan, log_file)
        start = recorder.start

        def start_then_lock_the_folder_then_get_the_stop_signal() -> None:
            start()
            plan.output_file.parent.chmod(READ_ONLY_FOLDER_MODE)
            supervisor._remember_stop_signal(signal.SIGINT, None)

        recorder.start = start_then_lock_the_folder_then_get_the_stop_signal
        return recorder

    dependencies.make_recorder = make_recorder_whose_folder_is_locked_before_the_stop
    try:
        assert supervisor.start_or_fail() is False
    finally:
        for folder in settings.recordings_dir.iterdir():
            folder.chmod(OWNER_ONLY_FOLDER_MODE)
    assert [shown["summary"] for shown in dependencies.notifier.shown] == ["Recording cancelled"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED
    assert status.folder != "" and Path(status.folder).exists()


def test_a_stop_requested_before_the_recorder_starts_cancels_the_session(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The stop landed before ffmpeg existed (while the devices were being resolved, say), so ffmpeg never got the
    # unit's signal. It used to be launched anyway, and recorded the room for another 16 seconds.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    supervisor._remember_stop_signal(signal.SIGINT, None)
    assert supervisor.start_or_fail() is False
    assert "recorder.start" not in events
    cancellation = dependencies.notifier.shown[-1]
    assert cancellation["summary"] == "Recording cancelled"
    assert cancellation.get("urgency", Urgency.NORMAL) == Urgency.NORMAL
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED
    assert list(settings.recordings_dir.iterdir()) == []


def obs_backend_factory_that_kills_the_recorder(dependencies):
    """Wrap the OBS factory so that the audio recorder dies while OBS is being launched."""
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_while_the_recorder_dies(sleep):
        obs = make_obs_backend(sleep)
        launch = obs.launch

        def launch_while_the_recorder_dies() -> None:
            dependencies.recorders[0].alive = False
            launch()

        obs.launch = launch_while_the_recorder_dies
        return obs

    return make_obs_backend_while_the_recorder_dies


def test_start_fails_when_the_recorder_died_during_a_failed_video_start(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", obs_failure="OBS is already open — close it"
    )
    dependencies.make_obs_backend = obs_backend_factory_that_kills_the_recorder(dependencies)
    with pytest.raises(SessionStartError, match="audio recorder"):
        supervisor.start()


def test_a_recorder_that_dies_while_obs_starts_hides_the_tray(paths, settings, laptop_graph, tmp_path) -> None:
    # The tray went up with the audio; a start that fails must not leave it claiming a recording.
    supervisor, events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", obs_failure="OBS is already open — close it"
    )
    dependencies.make_obs_backend = obs_backend_factory_that_kills_the_recorder(dependencies)
    assert supervisor.start_or_fail() is False
    assert "tray.hide" in events and dependencies.notifier.shown[-1]["summary"] == "Recording did not start"


def test_a_failed_start_says_so_before_it_hides_the_tray(paths, settings, laptop_graph, tmp_path) -> None:
    # The recorder is interrupted and OBS closed after the tray goes, and that takes seconds: the sticky notice must
    # already be up, or nothing would show the session in the meantime.
    supervisor, events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", obs_failure="OBS is already open — close it"
    )
    dependencies.make_obs_backend = obs_backend_factory_that_kills_the_recorder(dependencies)
    assert supervisor.start_or_fail() is False
    assert events.index("notify:recording:Recording did not start") < events.index("tray.hide")


def test_a_recorder_that_dies_while_the_video_starts_does_not_fail_the_start(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The video is recording, with its own audio tracks; the watchdog reports the dead recorder a moment later.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.make_obs_backend = obs_backend_factory_that_kills_the_recorder(dependencies)
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.RECORDING and status.mode == "video"


def test_an_audio_only_session_stops_itself_when_the_recorder_dies(paths, settings, laptop_graph, tmp_path) -> None:
    # It used to stay "Recording", with the timer running and a warning, while nothing was being recorded.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=60)
    supervisor.check_health(elapsed_s=65)
    assert events.count("request_stop") == 1
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert "stopped the session by itself" in notification["body"]


def test_a_video_session_keeps_running_when_only_the_audio_recorder_dies(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=30)
    assert "request_stop" not in events
    assert any(event.startswith("notify:warning:audio-recorder-stopped") for event in events)


def test_a_video_session_stops_itself_when_video_and_audio_are_both_gone(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.recorders[0].alive = False
    obs = dependencies.backends[0]
    assert obs.state is not None
    obs.state = dataclasses.replace(obs.state, written_at=obs.state.written_at - 60)  # OBS died; nobody writes
    supervisor.check_health(elapsed_s=30)
    assert "request_stop" not in events  # one report could be stale; the next check confirms it
    supervisor.check_health(elapsed_s=35)
    supervisor.check_health(elapsed_s=40)
    assert events.count("request_stop") == 1


def test_one_stale_obs_report_does_not_stop_a_video_session(paths, settings, laptop_graph, tmp_path) -> None:
    # The first health check after a resume from suspend can read OBS's last report before OBS has written a new
    # one. With the audio recorder already gone, that single reading used to be enough to end a live video.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.recorders[0].alive = False
    obs = dependencies.backends[0]
    assert obs.state is not None
    fresh_state = obs.state
    obs.state = dataclasses.replace(fresh_state, written_at=fresh_state.written_at - 60)
    supervisor.check_health(elapsed_s=30)
    obs.state = fresh_state
    supervisor.check_health(elapsed_s=35)
    obs.state = dataclasses.replace(fresh_state, written_at=fresh_state.written_at - 60)
    supervisor.check_health(elapsed_s=40)
    assert "request_stop" not in events


HEALTHY_LEVEL_LINE = "frame:{frame} pts:{pts} pts_time:{frame}\nlavfi.astats.Overall.RMS_level=-41.2\n"


STALL_WARNING_SUFFIX = "stalled"


def append_level(levels_file: Path, frame: int, level_line: str = HEALTHY_LEVEL_LINE) -> None:
    """Append one second's level to a track's levels file, as the recorder does."""
    with levels_file.open("a", encoding="utf-8") as levels:
        levels.write(level_line.format(frame=frame, pts=frame * METER_WINDOW_SAMPLES))


def stall_warnings(paths) -> list[str]:
    status = read_status(paths.status_file)
    assert status is not None
    return [warning for warning in status.warnings if warning.endswith(STALL_WARNING_SUFFIX)]


@pytest.mark.parametrize(
    ("stalled_track", "advancing_track", "expected_warning"),
    [("me", "them", "mic-track-stalled"), ("them", "me", "far-side-track-stalled")],
)
def test_watchdog_names_the_track_whose_levels_stop_while_the_other_advances(
    stalled_track, advancing_track, expected_warning, paths, settings, laptop_graph, tmp_path
) -> None:
    # A track that stops delivering audio stops writing levels; its last level stays healthy, so the silence check
    # never saw it.
    supervisor, _events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    for frame, elapsed_s in enumerate((5, 10, 15, 20, 25), start=1):
        append_level(paths.levels_file(advancing_track), frame)
        if elapsed_s <= 10:
            append_level(paths.levels_file(stalled_track), frame)
        supervisor.check_health(elapsed_s=elapsed_s)
        assert stall_warnings(paths) == ([expected_warning] if elapsed_s == 25 else [])


def test_watchdog_does_not_name_a_track_held_up_at_both_edges_of_a_stall(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # One stall can give the held-up track a growth at each edge: its last line lands just after a check, and after
    # the stall its first comes just before the stopped device's. The stopped device is then already coming back.
    supervisor, _events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    for frame, elapsed_s in enumerate((5, 10), start=1):
        append_level(paths.levels_file("me"), frame)
        append_level(paths.levels_file("them"), frame)
        supervisor.check_health(elapsed_s=elapsed_s)
    append_level(paths.levels_file("them"), 3)  # the held-up track's last line, after the check at 10 s
    supervisor.check_health(elapsed_s=15)
    supervisor.check_health(elapsed_s=20)
    append_level(paths.levels_file("them"), 4)  # its first after the stall, just before the microphone's
    supervisor.check_health(elapsed_s=25)
    assert stall_warnings(paths) == []


def test_watchdog_raises_one_warning_when_both_tracks_stop(paths, settings, laptop_graph, tmp_path) -> None:
    # What a stall on either device looks like: ffmpeg reads both inputs in step, so both meters freeze.
    supervisor, _events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    for frame, elapsed_s in enumerate((5, 10), start=1):
        append_level(paths.levels_file("me"), frame)
        append_level(paths.levels_file("them"), frame)
        supervisor.check_health(elapsed_s=elapsed_s)
    supervisor.check_health(elapsed_s=24)
    assert stall_warnings(paths) == []
    supervisor.check_health(elapsed_s=25)
    assert stall_warnings(paths) == ["both-tracks-stalled"]


def test_watchdog_keeps_naming_an_ended_track_while_the_other_pauses(paths, settings, laptop_graph, tmp_path) -> None:
    # Measured on ffmpeg 8.0: a stream that ends lets the other track go on, and that one may pause for a check.
    supervisor, _events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    for frame, elapsed_s in enumerate((5, 10, 15, 20, 25), start=1):
        if elapsed_s <= 10:
            append_level(paths.levels_file("me"), frame)
        append_level(paths.levels_file("them"), frame)
        supervisor.check_health(elapsed_s=elapsed_s)
    assert stall_warnings(paths) == ["mic-track-stalled"]
    supervisor.check_health(elapsed_s=30)
    assert stall_warnings(paths) == ["mic-track-stalled"]
    append_level(paths.levels_file("them"), 6)
    supervisor.check_health(elapsed_s=35)
    assert stall_warnings(paths) == ["mic-track-stalled"]


@pytest.mark.parametrize(("track_back_first", "held_up_track"), [("me", "them"), ("them", "me")])
def test_watchdog_does_not_blame_the_track_that_resumes_second(
    track_back_first, held_up_track, paths, settings, laptop_graph, tmp_path
) -> None:
    # Measured on ffmpeg 8.0: after a stall that held up both tracks, the stopped device's meter writes first, and
    # the held-up one up to a second later. A check in between must not name the held-up device.
    supervisor, _events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    for frame, elapsed_s in enumerate((5, 10), start=1):
        append_level(paths.levels_file("me"), frame)
        append_level(paths.levels_file("them"), frame)
        supervisor.check_health(elapsed_s=elapsed_s)
    supervisor.check_health(elapsed_s=25)
    assert stall_warnings(paths) == ["both-tracks-stalled"]
    append_level(paths.levels_file(track_back_first), 3)
    supervisor.check_health(elapsed_s=30)
    assert stall_warnings(paths) == []
    append_level(paths.levels_file(track_back_first), 4)
    append_level(paths.levels_file(held_up_track), 3)
    supervisor.check_health(elapsed_s=35)
    assert stall_warnings(paths) == []


SILENT_LEVEL_LINE = "frame:{frame} pts:{pts} pts_time:{frame}\nlavfi.astats.Overall.RMS_level=-inf\n"


def test_a_silent_far_side_is_not_taken_for_a_stalled_track(paths, settings, laptop_graph, tmp_path) -> None:
    # Seen live with a headset (2026-11-30): while nobody speaks, the recorder still writes a level every second,
    # "-inf" for digital silence, past PipeWire's suspend timeout too. Only a file that stops growing is a stall.
    supervisor, _events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    levels_file = paths.levels_file("them")
    levels_file.write_text("", encoding="utf-8")
    for second in range(1, 41):
        append_level(levels_file, second, SILENT_LEVEL_LINE)
        supervisor.check_health(elapsed_s=second)
    status = read_status(paths.status_file)
    assert status is not None and "far-side-track-stalled" not in status.warnings


def test_an_unreadable_audio_graph_is_not_taken_for_the_end_of_the_call(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # With no graph, "is a call running?" used to read as "no": two minutes of pw-dump failures raised "The call seems
    # over", and five more stopped a live recording. (The laptop snapshot has OBS on the mic, playing the call app.)
    successful_reads_left = 2  # the start, and one health check that sees the call

    def read_graph_until_pw_dump_breaks() -> PipeWireGraph:
        nonlocal successful_reads_left
        if successful_reads_left == 0:
            raise PipeWireError("pw-dump did not answer within 10 s")
        successful_reads_left -= 1
        return laptop_graph

    supervisor, events, _dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, read_graph=read_graph_until_pw_dump_breaks
    )
    for elapsed_s in range(10, 600, 5):
        supervisor.check_health(elapsed_s=elapsed_s)
    assert not any(event.startswith("notify:guard:") for event in events)
    assert "request_stop" not in events


def test_a_recorder_stopped_by_a_stop_already_under_way_is_not_reported_as_dead(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # systemd sends the stop signal to ffmpeg and to the supervisor at the same moment. A health check that is
    # reading the audio graph right then (its slow part) finds the recorder gone afterwards, before the supervisor
    # has handled its own signal; that is the stop working.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    fake_sleep = dependencies.sleep

    def read_graph_while_the_stop_signal_lands() -> PipeWireGraph:
        dependencies.recorders[0].alive = False  # ffmpeg exits on the unit's signal while pw-dump runs
        return laptop_graph

    def sleep_while_the_pending_stop_signal_is_handled(seconds: float) -> None:
        supervisor._remember_stop_signal(signal.SIGINT, None)  # what serving the pending events does
        fake_sleep(seconds)

    dependencies.read_graph = read_graph_while_the_stop_signal_lands
    dependencies.sleep = sleep_while_the_pending_stop_signal_is_handled
    supervisor.check_health(elapsed_s=60)
    assert "request_stop" not in events
    assert not any(event.startswith("notify:warning:") for event in events)
    supervisor.stop()
    assert final_notification(dependencies)["summary"] == "Saved 00:01"


def note_each_status_write(monkeypatch, events: list[str]) -> None:
    """Note in ``events`` every write of the status file, with the warnings it writes, and still write it."""

    def write_status_noting_the_write(path: Path, status: SessionStatus) -> None:
        events.append(f"status:{','.join(status.warnings)}")
        write_status(path, status)

    monkeypatch.setattr(session_module, "write_status", write_status_noting_the_write)


def note_each_tray_redraw(monkeypatch, tray, events: list[str]) -> None:
    """Note in ``events`` every redraw of the tray icon, with the icon it draws, and still draw it."""
    draw = tray.set_state

    def set_state_noting_the_redraw(icon_name: str, tooltip: str, menu) -> None:
        events.append(f"tray.set_state:{icon_name}")
        draw(icon_name, tooltip, menu)

    monkeypatch.setattr(tray, "set_state", set_state_noting_the_redraw)


def note_the_health_reads(monkeypatch, dependencies, events: list[str]) -> None:
    """Note in ``events`` each read of a health check: the audio graph, the recorder, the pause and OBS's report."""
    read_graph, sleep, recorder = dependencies.read_graph, dependencies.sleep, dependencies.recorders[0]
    is_alive = recorder.is_alive

    def read_graph_noting_the_read() -> PipeWireGraph:
        events.append("read_graph")
        return read_graph()

    def is_alive_noting_the_read() -> bool:
        events.append("recorder.is_alive")
        return is_alive()

    def sleep_noting_the_pause(seconds: float) -> None:
        events.append("sleep")
        sleep(seconds)

    monkeypatch.setattr(dependencies, "read_graph", read_graph_noting_the_read)
    monkeypatch.setattr(dependencies, "sleep", sleep_noting_the_pause)
    monkeypatch.setattr(recorder, "is_alive", is_alive_noting_the_read)
    for obs in dependencies.backends:
        read_state = obs.read_state

        def read_state_noting_the_read(read_state=read_state) -> ObsScriptState | None:
            events.append("obs.read_state")
            return read_state()

        monkeypatch.setattr(obs, "read_state", read_state_noting_the_read)


AUDIO_RECORDER_STOPPED_EVENT = "notify:warning:audio-recorder-stopped:Audio recorder stopped"


def test_a_health_check_reads_the_graph_then_the_recorder_once_then_obs(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # The recorder is read once, after the graph (the slow read, where a stop signal lands), and a recorder found gone
    # first waits for a pending stop signal; only then is OBS's report read.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    note_the_health_reads(monkeypatch, dependencies, events)
    checked_from = len(events)
    supervisor.check_health(elapsed_s=30)
    assert events[checked_from:] == ["read_graph", "recorder.is_alive", "obs.read_state"]
    dependencies.recorders[0].alive = False
    checked_from = len(events)
    supervisor.check_health(elapsed_s=35)
    assert events[checked_from:] == [
        "read_graph",
        "recorder.is_alive",
        "sleep",
        "obs.read_state",
        AUDIO_RECORDER_STOPPED_EVENT,
    ]


def test_a_health_check_that_finds_a_stop_under_way_reads_nothing_more(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # A recorder stopped by the stop is the stop working: the check neither reads OBS's report nor shows anything.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    note_the_health_reads(monkeypatch, dependencies, events)
    noted_sleep = dependencies.sleep

    def sleep_while_the_pending_stop_signal_is_handled(seconds: float) -> None:
        supervisor._remember_stop_signal(signal.SIGINT, None)  # what serving the pending events does
        noted_sleep(seconds)

    monkeypatch.setattr(dependencies, "sleep", sleep_while_the_pending_stop_signal_is_handled)
    dependencies.recorders[0].alive = False
    checked_from = len(events)
    supervisor.check_health(elapsed_s=30)
    assert events[checked_from:] == ["read_graph", "recorder.is_alive", "sleep"]


def test_a_health_check_reads_the_levels_before_obs(paths, settings, laptop_graph, tmp_path, monkeypatch) -> None:
    # Levels written while OBS's report is read count at the next check, not this one.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    for frame, elapsed_s in enumerate((5, 10), start=1):
        append_level(paths.levels_file("me"), frame)
        append_level(paths.levels_file("them"), frame)
        supervisor.check_health(elapsed_s=elapsed_s)
    obs = dependencies.backends[0]
    read_state = obs.read_state

    def read_state_while_both_tracks_resume() -> ObsScriptState | None:
        append_level(paths.levels_file("me"), 3)
        append_level(paths.levels_file("them"), 3)
        return read_state()

    monkeypatch.setattr(obs, "read_state", read_state_while_both_tracks_resume)
    supervisor.check_health(elapsed_s=25)
    assert stall_warnings(paths) == ["both-tracks-stalled"]


def test_a_check_that_finds_nothing_recording_warns_then_stops_and_asks_the_guard_nothing(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # At the soft cap the guard asks "Still recording after a long time" (see the soft-cap tests). A check that stops
    # the session for recording nothing shows its warnings and writes them first, then stops, and returns before the
    # guard and the tray's "Recording" redraw.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    note_each_status_write(monkeypatch, events)
    note_each_tray_redraw(monkeypatch, dependencies.trays[0], events)
    dependencies.recorders[0].alive = False
    checked_from = len(events)
    supervisor.check_health(elapsed_s=settings.soft_cap_s)
    assert events[checked_from:] == [
        AUDIO_RECORDER_STOPPED_EVENT,
        "notify:warning:call-not-routed:Is the call using this speaker?",
        "status:audio-recorder-stopped,call-not-routed",
        "request_stop",
        f"tray.set_state:{ICON_WORKING}",
        "notify:recording:Saving…",
    ]


def test_one_check_shows_then_closes_warnings_then_writes_them_then_asks_the_guard_then_redraws_the_tray(
    paths, settings, laptop_objects, laptop_graph, tmp_path, monkeypatch
) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    note_each_status_write(monkeypatch, events)
    note_each_tray_redraw(monkeypatch, dependencies.trays[0], events)
    microphone_name, speaker_name = laptop_graph.default_source_name, laptop_graph.default_sink_name
    dependencies.read_graph = lambda: graph_without(laptop_objects, [microphone_name])
    supervisor.check_health(elapsed_s=60)
    dependencies.read_graph = lambda: graph_without(laptop_objects, [microphone_name, speaker_name])
    checked_from = len(events)
    supervisor.check_health(elapsed_s=settings.soft_cap_s)
    assert events[checked_from:] == [
        "notify:warning:devices-missing:Recording device disconnected",
        "notify:warning:mic-silent:Your microphone seems dead",
        "notify.close:warning:microphone-missing",
        "status:devices-missing,mic-silent",
        "notify:guard:Still recording after a long time",
        f"tray.set_state:{ICON_RECORDING_WARNING}",
    ]


def test_a_warning_is_shown_once_closed_once_and_written_only_when_it_changes(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # With the video still recording, a dead audio recorder only warns, so the session stays up to see it come back.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    note_each_status_write(monkeypatch, events)
    checked_from = len(events)
    for frame, (elapsed_s, is_recorder_alive) in enumerate(((30, False), (35, False), (40, True), (45, True)), start=1):
        # Both tracks advance with sound, so the recorder's is the only warning.
        append_level(paths.levels_file("me"), frame)
        append_level(paths.levels_file("them"), frame)
        dependencies.recorders[0].alive = is_recorder_alive
        supervisor.check_health(elapsed_s=elapsed_s)
    assert events[checked_from:] == [
        AUDIO_RECORDER_STOPPED_EVENT,
        "status:audio-recorder-stopped",
        "notify.close:warning:audio-recorder-stopped",
        "status:",
    ]


def test_keep_recording_on_the_soft_cap_question_asks_again_a_soft_cap_after_the_click(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.check_health(elapsed_s=settings.soft_cap_s)
    question = dependencies.notifier.showing[GUARD_NOTIFICATION_KEY]
    clicked_at_s = settings.soft_cap_s + 60
    dependencies.clock.now_s = supervisor._started_at_s + clicked_at_s
    question["on_action"]("keep")
    assert events[-1] == "notify.close:guard"
    supervisor.check_health(elapsed_s=clicked_at_s + settings.soft_cap_s - 1)
    assert events.count("notify:guard:Still recording after a long time") == 1
    supervisor.check_health(elapsed_s=clicked_at_s + settings.soft_cap_s)
    assert events.count("notify:guard:Still recording after a long time") == 2


def test_a_stop_requested_before_the_start_touches_no_audio_device(paths, settings, laptop_graph, tmp_path) -> None:
    # A session that is already stopped must not even read the audio setup.
    graph_reads: list[str] = []

    def read_graph_noting_the_read() -> PipeWireGraph:
        graph_reads.append("read")
        return laptop_graph

    supervisor, _events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, read_graph=read_graph_noting_the_read
    )
    supervisor._remember_stop_signal(signal.SIGINT, None)
    assert supervisor.start_or_fail() is False
    assert graph_reads == []
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED


def test_a_stop_requested_while_the_devices_are_resolved_cancels_the_session(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)

    def read_graph_while_the_stop_signal_lands() -> PipeWireGraph:
        supervisor._remember_stop_signal(signal.SIGINT, None)
        return laptop_graph

    dependencies.read_graph = read_graph_while_the_stop_signal_lands
    assert supervisor.start_or_fail() is False
    assert "recorder.start" not in events
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED
    assert list(settings.recordings_dir.iterdir()) == []
    assert status.folder == "", "the status must not name a folder that is gone"


def test_a_warning_that_may_be_deliberate_is_not_a_problem_at_the_end(paths, settings, laptop_graph, tmp_path) -> None:
    # A microphone muted for a call one only listens to reads as silent. The warning says so while it lasts; a
    # complete recording must not end as "with problems" for it.
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.check_health(elapsed_s=0)
    supervisor.check_health(elapsed_s=12)
    assert any(event.startswith("notify:warning:mic-silent") for event in events)
    supervisor.stop()
    assert "notify.close:warning:mic-silent" in events
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01"
    assert notification["body"].splitlines() == [TRANSCRIPT_FOLLOWS_NOTE, str(folder)]


def test_the_soft_cap_still_asks_while_the_audio_graph_cannot_be_read(paths, settings, laptop_graph, tmp_path) -> None:
    successful_reads_left = 1  # the start

    def read_graph_until_pw_dump_breaks() -> PipeWireGraph:
        nonlocal successful_reads_left
        if successful_reads_left == 0:
            raise PipeWireError("pw-dump did not answer within 10 s")
        successful_reads_left -= 1
        return laptop_graph

    supervisor, events, _dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, read_graph=read_graph_until_pw_dump_breaks
    )
    supervisor.check_health(elapsed_s=settings.soft_cap_s)
    assert "notify:guard:Still recording after a long time" in events


@pytest.mark.parametrize(
    ("soft_cap_auto_stop", "promise"),
    [
        (SoftCapAutoStop.ALWAYS, "It stops by itself in 5 min unless you keep it going."),
        (SoftCapAutoStop.UNLESS_IN_CALL, "during a call, it waits for the call to end, at most 4 h more"),
        (SoftCapAutoStop.NEVER, "It keeps recording until you stop it."),
    ],
)
def test_the_soft_cap_question_says_what_happens_unanswered(
    paths, settings, laptop_graph, tmp_path, soft_cap_auto_stop: SoftCapAutoStop, promise: str
) -> None:
    settings = dataclasses.replace(settings, soft_cap_auto_stop=soft_cap_auto_stop)
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.check_health(elapsed_s=settings.soft_cap_s)
    (question,) = [
        shown for shown in dependencies.notifier.shown if shown["summary"] == "Still recording after a long time"
    ]
    assert promise in question["body"]


@pytest.mark.parametrize(
    ("soft_cap_auto_stop", "is_stopped"), [(SoftCapAutoStop.ALWAYS, True), (SoftCapAutoStop.UNLESS_IN_CALL, False)]
)
def test_an_unanswered_soft_cap_during_a_call_follows_the_setting(
    paths, settings, laptop_graph, tmp_path, soft_cap_auto_stop: SoftCapAutoStop, is_stopped: bool
) -> None:
    # The laptop snapshot has OBS capturing the mic: in an audio session it plays the call app here.
    settings = dataclasses.replace(settings, soft_cap_auto_stop=soft_cap_auto_stop)
    supervisor, events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.check_health(elapsed_s=settings.soft_cap_s)
    supervisor.check_health(elapsed_s=settings.soft_cap_s + settings.call_end_auto_stop_s)
    assert ("notify:guard:Stopping the recording" in events) is is_stopped


def test_a_recordings_folder_that_cannot_be_made_private_records_and_says_so(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # A FAT or exFAT stick: its folders are readable by everyone, and chmod is refused.
    settings.recordings_dir.mkdir(mode=0o755)
    settings.recordings_dir.chmod(0o755)
    act_like_a_fat_drive(monkeypatch, inside=settings.recordings_dir)
    _supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    assert folder.is_dir()
    recording = [shown for shown in dependencies.notifier.shown if shown["summary"].startswith("Recording ·")][-1]
    assert "could not be made private" in recording["body"]


def test_a_private_recordings_folder_gets_no_privacy_warning(paths, settings, laptop_graph, tmp_path) -> None:
    _supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    recording = [shown for shown in dependencies.notifier.shown if shown["summary"].startswith("Recording ·")][-1]
    assert "private" not in recording["body"]


# The "Recording" body's lines, in the code's words: written out here, so no test takes them from the code under test.
LAPTOP_MICROPHONE_LINE = f"Mic: {LAPTOP_MICROPHONE_DESCRIPTION}"
LAPTOP_SPEAKER_LINE = f"Speaker: {LAPTOP_SPEAKER_DESCRIPTION}"
SPEAKERS_IN_USE_LINE = "Speakers in use: your track will also pick up the other side."
FOLDER_NOT_PRIVATE_LINE = (
    "The meeting folder could not be made private: other users of this computer may read it. Its drive has no Unix "
    "permissions (FAT, exFAT, a network share?)."
)
# What a video start says when the disk is too full for video (``free_space_gb=10``).
LOW_DISK_VIDEO_LINE = "Video unavailable: only 10 GB free; video needs 20 GB."
HOW_TO_STOP_LINE = "Stop with the button here, your duotape key, or 'duotape stop'."
FAR_SIDE_RISK_LINE = (
    "WirePlumber 0.5.12 replaces a headset's speaker when it switches the headset to call mode, so the other side may "
    "not be recorded: start the call before the recording, or use another microphone (fixed in WirePlumber 0.5.13)."
)
HEADSET_DESCRIPTION = "Test Headphones"


def test_the_recording_notice_names_the_devices_and_says_the_speakers_are_shared(
    paths, settings, laptop_graph, tmp_path
) -> None:
    _supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    (recording,) = [shown for shown in dependencies.notifier.shown if shown["key"] == "recording"]
    assert (recording["summary"], recording["body"]) == (
        "Recording · audio only",
        f"{LAPTOP_MICROPHONE_LINE}\n{LAPTOP_SPEAKER_LINE}\n{SPEAKERS_IN_USE_LINE}",
    )
    assert (recording["urgency"], recording["icon"], recording["actions"]) == (Urgency.NORMAL, ICON_RECORDING, ())


def test_a_device_without_a_description_is_named_by_its_node_name(
    paths, settings, laptop_objects, laptop_graph, tmp_path
) -> None:
    undescribed_objects = copy_without_node_descriptions(laptop_objects)
    _supervisor, _events, dependencies, _folder = started_session(
        paths, settings, parse_pw_dump(undescribed_objects), tmp_path
    )
    body_lines = recording_notification_body(dependencies).splitlines()
    assert body_lines[:2] == [
        f"Mic: {laptop_graph.default_source_name}",
        f"Speaker: {laptop_graph.default_sink_name}",
    ]


def copy_without_node_descriptions(pw_objects: list[dict]) -> list[dict]:
    """Return a deep copy of ``pw_objects`` whose nodes have no ``node.description``."""
    undescribed_objects = json.loads(json.dumps(pw_objects))
    for pw_object in undescribed_objects:
        ((pw_object.get("info") or {}).get("props") or {}).pop("node.description", None)
    return undescribed_objects


def test_the_recording_notice_lists_every_note_in_order(paths, settings, laptop_graph, tmp_path, monkeypatch) -> None:
    # Shared speakers, a folder that cannot be made private, no video, and no tray icon: every line at once.
    settings.recordings_dir.mkdir(mode=0o755)
    act_like_a_fat_drive(monkeypatch, inside=settings.recordings_dir)
    _supervisor, _events, dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, mode="video", free_space_gb=10, tray_available=False
    )
    recording = dependencies.notifier.showing["recording"]
    assert recording["summary"] == "Recording · audio only"
    assert recording["body"].splitlines() == [
        LAPTOP_MICROPHONE_LINE,
        LAPTOP_SPEAKER_LINE,
        SPEAKERS_IN_USE_LINE,
        FOLDER_NOT_PRIVATE_LINE,
        LOW_DISK_VIDEO_LINE,
        HOW_TO_STOP_LINE,
    ]
    assert (recording["urgency"], recording["actions"]) == (Urgency.CRITICAL, (("stop", "Stop and save"),))


def test_the_recording_notice_puts_the_far_side_risk_after_the_devices(
    paths, settings, bluetooth_music_mode_graph, tmp_path, monkeypatch
) -> None:
    settings.recordings_dir.mkdir(mode=0o755)
    act_like_a_fat_drive(monkeypatch, inside=settings.recordings_dir)
    _supervisor, _events, dependencies, _folder = started_session(
        paths, settings, bluetooth_music_mode_graph, tmp_path, wireplumber_version=(0, 5, 12), tray_available=False
    )
    assert dependencies.notifier.showing["recording"]["body"].splitlines() == [
        f"Mic: {HEADSET_DESCRIPTION}",
        f"Speaker: {HEADSET_DESCRIPTION}",
        FAR_SIDE_RISK_LINE,
        FOLDER_NOT_PRIVATE_LINE,
        HOW_TO_STOP_LINE,
    ]


def test_a_video_recording_notice_says_video(paths, settings, laptop_graph, tmp_path) -> None:
    _supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    recording = dependencies.notifier.showing["recording"]
    assert (recording["summary"], recording["body"]) == (
        "Recording · video + audio",
        f"{LAPTOP_MICROPHONE_LINE}\n{LAPTOP_SPEAKER_LINE}\n{SPEAKERS_IN_USE_LINE}",
    )


# The guard's prompts share their buttons and look; only the summary and the promise differ.
GUARD_PROMPT_BUTTONS = (("stop", "Stop now"), ("keep", "Keep recording"))
AUTO_STOP_PROMISE = "It stops by itself in 5 min unless you keep it going."


@pytest.mark.parametrize("call_end_auto_stop_s", [5 * 60, 10 * 60])
def test_the_call_ended_prompt_says_when_it_stops_and_offers_both_answers(
    paths, settings, laptop_graph, tmp_path, call_end_auto_stop_s: int
) -> None:
    settings = dataclasses.replace(settings, call_end_auto_stop_s=call_end_auto_stop_s)
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor._handle_guard(GuardAction.PROMPT_CALL_ENDED)
    prompt = dependencies.notifier.showing[GUARD_NOTIFICATION_KEY]
    minutes = call_end_auto_stop_s // 60
    assert (prompt["summary"], prompt["body"]) == (
        "The call seems over — still recording",
        f"It stops by itself in {minutes} min unless you keep it going.",
    )
    assert (prompt["urgency"], prompt["icon"], prompt["actions"]) == (
        Urgency.CRITICAL,
        ICON_RECORDING_WARNING,
        GUARD_PROMPT_BUTTONS,
    )


@pytest.mark.parametrize(
    ("soft_cap_auto_stop", "promise"),
    [
        (SoftCapAutoStop.ALWAYS, AUTO_STOP_PROMISE),
        (
            SoftCapAutoStop.UNLESS_IN_CALL,
            "It stops by itself in 5 min unless you keep it going; during a call, it waits for the call to end, at "
            "most 4 h more.",
        ),
        (SoftCapAutoStop.NEVER, "It keeps recording until you stop it."),
    ],
)
def test_the_soft_cap_prompt_is_shown_whole(
    paths, settings, laptop_graph, tmp_path, soft_cap_auto_stop: SoftCapAutoStop, promise: str
) -> None:
    settings = dataclasses.replace(settings, soft_cap_auto_stop=soft_cap_auto_stop)
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor._handle_guard(GuardAction.PROMPT_SOFT_CAP)
    prompt = dependencies.notifier.showing[GUARD_NOTIFICATION_KEY]
    assert (prompt["summary"], prompt["body"]) == ("Still recording after a long time", promise)
    assert (prompt["urgency"], prompt["icon"], prompt["actions"]) == (
        Urgency.CRITICAL,
        ICON_RECORDING_WARNING,
        GUARD_PROMPT_BUTTONS,
    )


def test_an_unanswered_prompt_says_it_stops_because_nobody_answered(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor._handle_guard(GuardAction.PROMPT_CALL_ENDED)
    supervisor._handle_guard(GuardAction.AUTO_STOP)
    auto_stop = [shown for shown in dependencies.notifier.shown if shown["key"] == GUARD_NOTIFICATION_KEY][-1]
    assert auto_stop == {
        "key": GUARD_NOTIFICATION_KEY,
        "summary": "Stopping the recording",
        "body": "Nobody answered.",
        "urgency": Urgency.NORMAL,
        "icon": ICON_WORKING,
    }
    assert "request_stop" in events


SEPARATE_TRACK_AUDIO_NOT_SAVED_PROBLEM = "The separate-track audio was not saved; the video has its own audio tracks."


def test_a_video_saved_without_its_audio_file_says_the_separate_tracks_are_missing(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert notification["body"].splitlines()[-3:] == [
        SEPARATE_TRACK_AUDIO_NOT_SAVED_PROBLEM,
        TRANSCRIPT_FOLLOWS_NOTE,
        str(folder),
    ]
    assert (notification["urgency"], notification["icon"]) == (Urgency.CRITICAL, ICON_WARNING)
    status = read_status(paths.status_file)
    assert status is not None and status.warnings[-1] == SEPARATE_TRACK_AUDIO_NOT_SAVED_PROBLEM


def test_a_failed_recording_lists_its_problems_then_the_folder(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor._stop_problems.append("A problem.")
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    notification = final_notification(dependencies)
    assert (notification["summary"], notification["body"]) == (
        "Recording failed: no audio was saved",
        f"A problem.\n{folder}",
    )
    assert (notification["urgency"], notification["icon"]) == (Urgency.CRITICAL, ICON_WARNING)


def test_a_clean_save_is_shown_at_normal_urgency_with_the_app_icon(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.stop()
    notification = final_notification(dependencies)
    assert notification == {
        "key": "recording",
        "summary": "Saved 00:01",
        "body": f"{TRANSCRIPT_FOLLOWS_NOTE}\n{folder}",
        "urgency": Urgency.NORMAL,
        "icon": ICON_APP,
    }


def test_an_obs_left_open_is_not_blamed_on_a_tray_that_went_away(paths, settings, laptop_graph, tmp_path) -> None:
    # With GNOME's tray gone (it goes while the screen is locked), SIGINT still closed a hidden OBS 32.1 at once
    # (live check, 2026-11-26), so a lost tray explains nothing.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.trays[0].on_host_lost()
    dependencies.backends[0].shutdown = lambda: False
    supervisor.stop()
    body = final_notification(dependencies)["body"]
    assert "OBS could not be closed. Close it yourself, or duotape closes it at the next start." in body
    assert "tray" not in body and "locked" not in body


def test_a_transcription_job_that_cannot_be_written_is_reported(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def cannot_write_the_job(_recording: Path, _language: str) -> None:
        raise OSError(28, "No space left on device")

    dependencies.launch_transcription = cannot_write_the_job
    supervisor.stop()
    assert any(shown["summary"] == "Transcription did not start" for shown in dependencies.notifier.shown)


def test_without_whisper_the_saved_notification_says_why_and_no_transcription_starts(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, dependencies, folder = started_session(
        paths, settings, laptop_graph, tmp_path, transcriber_ready=False
    )
    supervisor.stop()
    assert not any(event.startswith("transcribe:") for event in events)
    final = final_notification(dependencies)
    assert final["summary"] == "Saved 00:01"
    note = "No transcript: whisper.cpp is not set up (see duotape doctor)"
    body_lines = final["body"].splitlines()
    assert note in body_lines
    assert body_lines.index(note) < body_lines.index(str(folder))
    assert final["urgency"] == Urgency.NORMAL


def test_saved_says_the_transcript_follows(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.stop()
    assert final_notification(dependencies)["body"].splitlines() == [TRANSCRIPT_FOLLOWS_NOTE, str(folder)]


def test_saved_says_nothing_of_a_transcript_when_none_is_wanted(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(
        paths, settings, laptop_graph, tmp_path, transcribe=False
    )
    supervisor.stop()
    assert final_notification(dependencies)["body"] == str(folder)


def test_saved_lists_the_problems_then_the_transcript_note_then_the_folder(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor._stop_problems.append("A problem.")
    supervisor.stop()
    assert final_notification(dependencies)["body"].splitlines() == [
        "A problem.",
        TRANSCRIPT_FOLLOWS_NOTE,
        str(folder),
    ]


def test_a_disabled_transcript_says_nothing_about_whisper(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, transcribe=False, transcriber_ready=False
    )
    supervisor.stop()
    assert "whisper.cpp" not in final_notification(dependencies)["body"]


def test_a_stop_without_transcript_says_nothing_about_whisper(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, transcriber_ready=False
    )
    request_stop_without_transcription(paths)
    supervisor.stop()
    assert "whisper.cpp" not in final_notification(dependencies)["body"]


def icon_of(shown: dict) -> str:
    """The icon a notification was shown with; a call that names none gets the app icon."""
    return shown.get("icon", ICON_APP)


def test_a_warning_while_recording_keeps_the_room_red(paths, settings, laptop_graph, tmp_path) -> None:
    # With the video still recording, a dead audio recorder only warns: the session stays up.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=60)
    assert dependencies.trays[0].states[-1] == ICON_RECORDING_WARNING
    warning = next(shown for shown in dependencies.notifier.shown if shown["key"].startswith("warning:"))
    assert warning["icon"] == ICON_RECORDING_WARNING


def test_a_missing_microphone_keeps_the_room_red(paths, settings, laptop_objects, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.read_graph = lambda: graph_without(laptop_objects, [laptop_graph.default_source_name])
    supervisor.check_health(elapsed_s=60)
    assert dependencies.trays[0].states[-1] == ICON_RECORDING_WARNING
    missing_warnings = [
        shown
        for shown in dependencies.notifier.shown
        if shown["key"].startswith("warning:") and "missing" in shown["key"]
    ]
    assert [shown["key"] for shown in missing_warnings] == ["warning:microphone-missing"]
    assert {shown["icon"] for shown in missing_warnings} == {ICON_RECORDING_WARNING}


def test_a_warning_has_a_stop_and_save_button(paths, settings, laptop_objects, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.read_graph = lambda: graph_without(laptop_objects, [laptop_graph.default_source_name])
    supervisor.check_health(elapsed_s=60)
    warning = next(shown for shown in dependencies.notifier.shown if shown["key"].startswith("warning:"))
    assert warning["actions"] == (("stop", "Stop and save"),)
    assert warning["body"] == (
        f"{LAPTOP_MICROPHONE_DESCRIPTION} disappeared; your track may now come from another microphone."
    )
    warning["on_action"]("stop")
    assert "request_stop" in events


def test_losing_the_speaker_too_replaces_the_microphone_warning(
    paths, settings, laptop_objects, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    microphone_name, speaker_name = laptop_graph.default_source_name, laptop_graph.default_sink_name
    dependencies.read_graph = lambda: graph_without(laptop_objects, [microphone_name])
    supervisor.check_health(elapsed_s=60)
    dependencies.read_graph = lambda: graph_without(laptop_objects, [microphone_name, speaker_name])
    supervisor.check_health(elapsed_s=65)
    showing_warnings = {key for key in dependencies.notifier.showing if key.startswith("warning:")}
    assert showing_warnings == {"warning:devices-missing"}
    assert "notify.close:warning:microphone-missing" in dependencies.notifier.events


def test_nothing_is_red_once_the_recording_stops(paths, settings, laptop_graph, tmp_path) -> None:
    # With the video still recording, a dead audio recorder only warns: the session stays up.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=60)
    supervisor._handle_guard(GuardAction.PROMPT_CALL_ENDED)
    showing = dependencies.notifier.showing
    warning_keys = [key for key in showing if key.startswith("warning:")]
    assert warning_keys, "a warning must be active before the stop"
    assert {icon_of(notice) for notice in showing.values()} >= {ICON_RECORDING, ICON_RECORDING_WARNING}
    assert GUARD_NOTIFICATION_KEY in showing
    supervisor.stop()
    red_notices = [notice["summary"] for notice in showing.values() if icon_of(notice).startswith(ICON_RECORDING)]
    assert red_notices == []
    assert GUARD_NOTIFICATION_KEY not in showing
    assert dependencies.trays[0].states[-1] == ICON_WORKING
    saved_notice = dependencies.listening_copy_jobs[0].saved_notice
    assert saved_notice is not None
    assert not saved_notice.icon.startswith(ICON_RECORDING)


def test_the_starting_notices_are_red(paths, settings, laptop_graph, tmp_path) -> None:
    _supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    starting_notices = [shown for shown in dependencies.notifier.shown if shown["key"] == "recording"]
    assert [shown["icon"] for shown in starting_notices] == [ICON_RECORDING, ICON_RECORDING]


def end_with_a_clean_save(supervisor, dependencies, folder) -> None:
    supervisor.stop()


def end_with_a_wrong_track_count(supervisor, dependencies, folder) -> None:
    dependencies.probe_audio_stream_count = lambda _recording: 1
    supervisor.stop()


def end_without_an_audio_file(supervisor, dependencies, folder) -> None:
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()


@pytest.mark.parametrize(
    ("end_the_session", "expected_icon"),
    [
        (end_with_a_clean_save, ICON_APP),
        (end_with_a_wrong_track_count, ICON_WARNING),
        (end_without_an_audio_file, ICON_WARNING),
    ],
)
def test_each_end_shows_its_icon(paths, settings, laptop_graph, tmp_path, end_the_session, expected_icon) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    end_the_session(supervisor, dependencies, folder)
    assert final_notification(dependencies)["icon"] == expected_icon


def test_a_cancelled_start_shows_the_idle_icon(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)
    assert supervisor.start_or_fail() is False
    assert final_notification(dependencies)["icon"] == ICON_IDLE


def test_saving_shows_the_working_icon(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    saving_notice = dependencies.notifier.shown[-1]
    assert (saving_notice["summary"], saving_notice["icon"]) == ("Saving…", ICON_WORKING)
    assert dependencies.trays[0].states[-1] == ICON_WORKING


def test_a_start_failure_shows_the_warning_icon(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, missing_tools=["ffmpeg"]
    )
    assert supervisor.start_or_fail() is False
    assert final_notification(dependencies)["icon"] == ICON_WARNING


def test_an_unanswered_guard_stop_shows_the_working_icon_and_the_prompt_is_red(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor._handle_guard(GuardAction.PROMPT_CALL_ENDED)
    supervisor._handle_guard(GuardAction.AUTO_STOP)
    prompt, auto_stop = [shown for shown in dependencies.notifier.shown if shown["key"] == "guard"]
    assert prompt["icon"] == ICON_RECORDING_WARNING
    assert (auto_stop["summary"], auto_stop["icon"]) == ("Stopping the recording", ICON_WORKING)


def test_the_listening_copy_and_transcription_failures_show_the_warning_icon(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def fail_to_launch(*_arguments: object) -> None:
        raise OSError(28, "No space left on device")

    dependencies.launch_listening_copy = fail_to_launch
    dependencies.launch_transcription = fail_to_launch
    supervisor.stop()
    failure_notices = [
        shown
        for shown in dependencies.notifier.shown
        if shown["summary"] in ("No listening copy", "Transcription did not start")
    ]
    assert len(failure_notices) == 2
    assert {icon_of(shown) for shown in failure_notices} == {ICON_WARNING}


def test_the_tray_says_how_long_and_in_what_mode(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    assert dependencies.trays[0].menus[-1][1] == ()
    supervisor.check_health(elapsed_s=754)
    # The laptop graph asks "Is the call using this speaker?" by now, so only the status line is compared.
    assert dependencies.trays[0].menus[-1][0] == "Recording 12:34 · audio only"


def test_the_tray_lists_the_active_warnings(paths, settings, laptop_objects, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.read_graph = lambda: graph_without(laptop_objects, [laptop_graph.default_source_name])
    supervisor.check_health(elapsed_s=60)
    assert dependencies.trays[0].menus[-1][1] == ("⚠ Recording device disconnected",)


def test_a_warning_leaves_the_tray_when_it_clears_and_none_is_left_after_the_stop(
    paths, settings, laptop_objects, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    tray = dependencies.trays[0]
    dependencies.read_graph = lambda: graph_without(laptop_objects, [laptop_graph.default_source_name])
    supervisor.check_health(elapsed_s=6)
    assert tray.menus[-1][1] == ("⚠ Recording device disconnected",)
    dependencies.read_graph = lambda: laptop_graph
    supervisor.check_health(elapsed_s=8)
    assert tray.menus[-1][1] == () and tray.states[-1] == ICON_RECORDING
    assert "warning:microphone-missing" not in dependencies.notifier.showing
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == []
    dependencies.read_graph = lambda: graph_without(laptop_objects, [laptop_graph.default_source_name])
    supervisor.check_health(elapsed_s=9)
    assert tray.menus[-1][1] == ("⚠ Recording device disconnected",)
    supervisor.stop()
    assert tray.menus[-1] == ("Saving…", ())
    assert not any(key.startswith("warning:") for key in dependencies.notifier.showing)


def test_describe_recording_leaves_the_time_out_when_it_is_not_known() -> None:
    assert describe_recording(754, "audio") == "Recording 12:34 · audio only"
    assert describe_recording(None, "video") == "Recording · video + audio"


def test_describe_mode_uses_the_mode_words_and_passes_an_unknown_mode_through() -> None:
    assert describe_mode("audio") == "audio only"
    assert describe_mode("video") == "video + audio"
    assert describe_mode("hologram") == "hologram"


# --- discard ----------------------------------------------------------------------------------------------------

DISCARD_QUESTION_KEY = "discard-question"
THIS_INVOCATION_ID = "4f0c2a7d9e1b4c3a8d6e5f7a9b0c1d2e"
AN_EARLIER_INVOCATION_ID = "0a1b2c3d4e5f60718293a4b5c6d7e8f9"
# The recording's start time (fakes.FIXED_NOW) as the discard question gives it.
FIXED_START_CLOCK_TIME = "15:00"
LEVEL_FILE_CONTENT = "-20"
# How long a video's file was written before this recording began, in a test of a video that is not this one's.
SECONDS_BEFORE_THE_START = 3600


def click_on_the_discard_question(dependencies, action_id: str) -> None:
    """Click a button of the discard question on screen, through the callback it was shown with."""
    dependencies.notifier.showing[DISCARD_QUESTION_KEY]["on_action"](action_id)


def discard_from_the_tray(supervisor, dependencies) -> None:
    """Choose "Discard recording…" in the tray menu, then "Discard" in the question it asks."""
    supervisor.on_menu_item(DISCARD_ITEM_ID)
    click_on_the_discard_question(dependencies, "discard")


def write_the_level_files(paths) -> list[Path]:
    """Write both tracks' level files, as the recorder does while it records; return their paths."""
    level_files = [paths.levels_file(THEM_TRACK), paths.levels_file(ME_TRACK)]
    for level_file in level_files:
        level_file.write_text(LEVEL_FILE_CONTENT)
    return level_files


@pytest.mark.parametrize(
    ("mode", "what_is_deleted"), [("audio", "the audio"), ("video", "the audio and the screen video")]
)
def test_the_discard_item_asks_first(paths, settings, laptop_graph, tmp_path, mode, what_is_deleted) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode=mode)
    assert DISCARD_ITEM_ID in dependencies.trays[0].menu_ids[-1]
    supervisor.on_menu_item(DISCARD_ITEM_ID)
    question = dependencies.notifier.shown[-1]
    assert question["key"] == DISCARD_QUESTION_KEY
    assert question["summary"] == "Discard this recording?"
    what_will_be_deleted = f"Everything recorded since {FIXED_START_CLOCK_TIME} will be deleted: {what_is_deleted}."
    assert question["body"] == f"{what_will_be_deleted} This cannot be undone."
    assert question["urgency"] == Urgency.CRITICAL
    # No "default" action: a click on the question's body keeps recording.
    assert list(question["actions"]) == [("keep", "Keep recording"), ("discard", "Discard")]
    assert "request_stop" not in events
    status = read_status(paths.status_file)
    assert status is not None and not status.is_discard_requested


def test_keep_recording_closes_the_question(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor._handle_guard(GuardAction.PROMPT_CALL_ENDED)
    supervisor.on_menu_item(DISCARD_ITEM_ID)
    click_on_the_discard_question(dependencies, "keep")
    assert DISCARD_QUESTION_KEY not in dependencies.notifier.showing
    assert "request_stop" not in events
    # The guard's question has its own "Keep recording", with the same action id; this one leaves it alone.
    assert GUARD_NOTIFICATION_KEY in dependencies.notifier.showing
    assert dependencies.trays[0].states[-1] == ICON_RECORDING


def test_discard_shows_discarding_never_saving(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    tray = dependencies.trays[0]
    discard_from_the_tray(supervisor, dependencies)
    assert (tray.states[-1], tray.tooltips[-1], tray.status_lines[-1]) == (
        ICON_WORKING,
        "duotape: discarding…",
        "Discarding…",
    )
    assert tray.menu_ids[-1] == [STATUS_ITEM_ID, STATUS_SEPARATOR_ITEM_ID, OPEN_FOLDER_ITEM_ID]
    discarding_notice = dependencies.notifier.showing["recording"]
    assert (discarding_notice["summary"], discarding_notice["body"], discarding_notice["icon"]) == (
        "Discarding…",
        "Deleting this recording's files.",
        ICON_WORKING,
    )
    supervisor.stop()
    assert "Saving…" not in recording_notification_summaries(dependencies)
    assert "Saving…" not in tray.status_lines


def test_the_discard_is_written_before_the_stop(paths, settings, laptop_graph, tmp_path) -> None:
    # A crash between the two must leave a status the after-session step finishes as a discard, never as a save.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    discard_flags_at_the_stop_request: list[bool] = []

    def request_stop_noting_the_status() -> None:
        status = read_status(paths.status_file)
        assert status is not None
        discard_flags_at_the_stop_request.append(status.is_discard_requested)

    dependencies.request_stop = request_stop_noting_the_status
    discard_from_the_tray(supervisor, dependencies)
    assert discard_flags_at_the_stop_request == [True]


def test_a_discard_never_moves_the_video(paths, settings, laptop_graph, tmp_path, monkeypatch) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    obs = dependencies.backends[0]
    # Recorded rather than raised: the stop's steps isolate failures, and would swallow an assertion raised here.
    moved_videos: list[Path] = []

    def move_noting_the_video(video_file: Path, _meeting_folder: Path) -> None:
        moved_videos.append(video_file)

    monkeypatch.setattr(obs_stop_module, "move_video_into_meeting_folder", move_noting_the_video)
    delete_recording_files = session_discard_module.delete_recording_files
    videos_at_the_deletion: list[tuple[Path | None, bytes]] = []

    def delete_noting_the_video(meeting_folder, video_file, **options):
        videos_at_the_deletion.append((video_file, video_file.read_bytes() if video_file else b""))
        return delete_recording_files(meeting_folder, video_file, **options)

    monkeypatch.setattr(session_discard_module, "delete_recording_files", delete_noting_the_video)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    assert moved_videos == []
    # Deleted where OBS wrote it, with OBS's content: never moved into the meeting folder, never copied.
    assert videos_at_the_deletion == [(obs.recording_file, b"mp4")]
    assert not obs.recording_file.exists()
    assert not folder.exists()
    assert list(settings.recordings_dir.iterdir()) == []
    assert final_notification(dependencies)["summary"] == "Recording discarded"


def test_a_clean_discard_ends_cancelled(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    level_files = write_the_level_files(paths)
    request_stop_without_transcription(paths)  # `duotape stop --no-transcript`, overtaken by the discard
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.phase, status.folder, status.warnings) == (SessionPhase.CANCELLED, "", [])
    assert status.is_discard_requested
    end_notice = final_notification(dependencies)
    assert (end_notice["summary"], end_notice["body"], end_notice["icon"]) == (
        "Recording discarded",
        "Nothing was saved.",
        ICON_IDLE,
    )
    assert end_notice.get("urgency", Urgency.NORMAL) == Urgency.NORMAL
    assert not any(event.startswith(("listening-copy:", "transcribe:")) for event in events)
    assert not paths.stop_request_file.exists()
    assert not folder.exists()
    assert not any(level_file.exists() for level_file in level_files)
    assert events[-1] == "tray.hide"


def test_a_discard_that_leaves_files_says_what(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    notes_file = folder / "notes.txt"
    notes_file.write_text("agenda")
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    files_kept_sentence = f"Your other files in {folder} were kept."
    end_notice = final_notification(dependencies)
    assert (end_notice["summary"], end_notice["body"]) == ("Discarded, with problems", files_kept_sentence)
    assert (end_notice["urgency"], end_notice["icon"]) == (Urgency.CRITICAL, ICON_WARNING)
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.phase, status.folder, status.warnings) == (
        SessionPhase.CANCELLED,
        str(folder),
        [files_kept_sentence],
    )
    assert notes_file.exists()
    assert not (folder / f"{folder.name}.mka").exists()


MOVED_DURING_THE_RECORDING = "it was moved or renamed during the recording"


def test_a_meeting_folder_renamed_while_recording_is_named_not_called_discarded(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # ffmpeg writes through the file it opened at the start, so the audio is now under the new name, out of reach of
    # a deletion by known names: the discard must say so, never "Recording discarded".
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    renamed_folder = folder.with_name("standup-with-the-board")
    folder.rename(renamed_folder)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    folder_moved_sentence = f"Could not delete {folder}: {MOVED_DURING_THE_RECORDING}."
    end_notice = final_notification(dependencies)
    assert (end_notice["summary"], end_notice["body"]) == ("Discarded, with problems", folder_moved_sentence)
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == [folder_moved_sentence]
    assert (renamed_folder / f"{folder.name}.mka").exists()  # nothing outside the known paths is touched


def test_an_audio_file_moved_out_of_the_meeting_folder_is_named(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    audio_file = folder / f"{folder.name}.mka"
    moved_audio_file = tmp_path / "keep-this.mka"
    audio_file.rename(moved_audio_file)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    audio_moved_sentence = f"Could not delete {audio_file}: {MOVED_DURING_THE_RECORDING}."
    end_notice = final_notification(dependencies)
    assert (end_notice["summary"], end_notice["body"]) == ("Discarded, with problems", audio_moved_sentence)
    assert moved_audio_file.exists()
    assert not folder.exists()  # its log was deleted, and nothing else was in it


def test_a_handed_back_video_that_does_not_exist_is_never_called_discarded(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    obs = dependencies.backends[0]
    obs.stop_recording = lambda: obs.recording_file  # handed back, but nothing is at that path
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    no_video_sentence = f"No video file was found; look in {settings.recordings_dir}."
    end_notice = final_notification(dependencies)
    assert (end_notice["summary"], end_notice["body"]) == ("Discarded, with problems", no_video_sentence)


def stop_by_key(supervisor) -> None:
    supervisor._remember_stop_signal(signal.SIGINT, None)
    supervisor.stop()


def stop_from_the_menu(supervisor) -> None:
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)


def stop_by_the_guard(supervisor) -> None:
    supervisor._handle_guard(GuardAction.AUTO_STOP)


@pytest.mark.parametrize("stop_the_session", [stop_by_key, stop_from_the_menu, stop_by_the_guard])
def test_any_stop_closes_the_question(paths, settings, laptop_graph, tmp_path, stop_the_session) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.on_menu_item(DISCARD_ITEM_ID)
    stop_the_session(supervisor)
    assert f"notify.close:{DISCARD_QUESTION_KEY}" in events
    assert DISCARD_QUESTION_KEY not in dependencies.notifier.showing


def click_discard_after_the_key(supervisor, dependencies, click_discard: Callable[[], None]) -> None:
    supervisor._remember_stop_signal(signal.SIGINT, None)
    click_discard()
    supervisor.stop()


def click_discard_during_the_save(supervisor, dependencies, click_discard: Callable[[], None]) -> None:
    sleep = dependencies.sleep

    def sleep_then_click_discard(seconds: float) -> None:
        sleep(seconds)
        click_discard()

    dependencies.sleep = sleep_then_click_discard
    supervisor._remember_stop_signal(signal.SIGINT, None)
    supervisor.stop()


@pytest.mark.parametrize("click_late", [click_discard_after_the_key, click_discard_during_the_save])
def test_a_discard_clicked_after_a_stop_began_deletes_nothing(
    paths, settings, laptop_graph, tmp_path, click_late
) -> None:
    # The question was left open and the user pressed the key: the save goes on, and nothing is deleted.
    supervisor, events, dependencies, folder = started_session(
        paths, settings, laptop_graph, tmp_path, recorder_exit_delay_s=1.0
    )
    supervisor.on_menu_item(DISCARD_ITEM_ID)
    question = dependencies.notifier.showing[DISCARD_QUESTION_KEY]
    click_late(supervisor, dependencies, lambda: question["on_action"]("discard"))
    assert final_notification(dependencies)["summary"].startswith("Saved ")
    assert (folder / f"{folder.name}.mka").exists()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED and not status.is_discard_requested
    assert "request_stop" not in events
    assert "Discarding…" not in recording_notification_summaries(dependencies)


def test_a_discard_request_for_this_recording_discards(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(
        paths, settings, laptop_graph, tmp_path, invocation_id=THIS_INVOCATION_ID
    )
    assert supervisor.on_discard_request(THIS_INVOCATION_ID) == "discarding"
    assert supervisor.on_discard_request(THIS_INVOCATION_ID) == "discarding"  # asked twice, discarded once
    assert events.count("request_stop") == 1
    supervisor.stop()
    assert final_notification(dependencies)["summary"] == "Recording discarded"
    assert not folder.exists()


def test_a_discard_for_an_earlier_session_is_refused(paths, settings, laptop_graph, tmp_path) -> None:
    # `duotape discard` was answered "y" after the recording it asked about ended and this one began.
    supervisor, events, dependencies, folder = started_session(
        paths, settings, laptop_graph, tmp_path, invocation_id=THIS_INVOCATION_ID
    )
    assert supervisor.on_discard_request(AN_EARLIER_INVOCATION_ID) == "not-that-recording"
    assert supervisor.on_discard_request("") == "not-that-recording"
    assert "request_stop" not in events
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.RECORDING and not status.is_discard_requested
    supervisor.stop()
    assert final_notification(dependencies)["summary"].startswith("Saved ")
    assert (folder / f"{folder.name}.mka").exists()


def test_a_discard_during_the_save_is_too_late(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.on_menu_item(STOP_AND_SAVE_ITEM_ID)
    assert supervisor.on_discard_request("") == "too-late"
    supervisor.stop()
    assert supervisor.on_discard_request("") == "too-late"
    assert final_notification(dependencies)["summary"].startswith("Saved ")
    assert (folder / f"{folder.name}.mka").exists()


def discard_in_the_recorders_first_second(supervisor, dependencies, answers: list[str]) -> None:
    """Ask for a discard at the start's first wait: the recorder's settle second, which serves D-Bus calls."""
    sleep = dependencies.sleep

    def sleep_then_ask_for_a_discard_once(seconds: float) -> None:
        sleep(seconds)
        if not answers:
            answers.append(supervisor.on_discard_request(""))

    dependencies.sleep = sleep_then_ask_for_a_discard_once


def test_a_discard_during_the_start_says_discarded(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    answers: list[str] = []
    discard_in_the_recorders_first_second(supervisor, dependencies, answers)
    assert supervisor.start_or_fail() is False
    assert answers == ["discarding"]
    assert "tray.show" not in events
    summaries = recording_notification_summaries(dependencies)
    assert summaries[-1] == "Recording discarded" and "Recording cancelled" not in summaries
    assert final_notification(dependencies)["icon"] == ICON_IDLE
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.phase, status.folder, status.warnings) == (SessionPhase.CANCELLED, "", [])
    assert list(settings.recordings_dir.iterdir()) == []
    assert dependencies.session_controls[0].is_closed


def test_without_buttons_the_menu_offers_no_discard(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, notifier_shows_buttons=False
    )
    can_show_buttons = dependencies.notifier.can_show_buttons
    button_checks: list[bool] = []

    def can_show_buttons_counted() -> bool:
        button_checks.append(can_show_buttons())
        return button_checks[-1]

    dependencies.notifier.can_show_buttons = can_show_buttons_counted
    supervisor.start()
    supervisor.check_health(elapsed_s=60)
    tray = dependencies.trays[0]
    assert len(tray.menu_ids) > 1
    assert all(DISCARD_ITEM_ID not in menu_ids for menu_ids in tray.menu_ids)
    assert button_checks == [False]  # asked once, when the tray is made


OBS_STILL_OPEN_SENTENCE = "OBS could not be closed. Close it yourself, or duotape closes it at the next start."


def leave_the_obs_stop_unconfirmed(obs) -> None:
    """Make OBS hand back no video at the stop, keep reporting that it records, and not exit when asked to close."""
    obs.stop_recording = lambda: None
    obs.shutdown = lambda: False


def confirm_the_obs_stop_by_its_report(obs) -> None:
    """Make OBS hand back no video at the stop, then report (freshly) that it stopped recording; it stays open."""
    obs.stop_recording = lambda: None
    obs.state = dataclasses.replace(obs.state, recording=False)
    obs.shutdown = lambda: False


def confirm_the_obs_stop_by_its_exit(obs) -> None:
    """Make OBS hand back no video at the stop and keep reporting that it records, then exit when asked to close."""
    obs.stop_recording = lambda: None


def report_this_recordings_video(obs) -> str:
    """Make OBS report the video of this recording, written since it began; return its path."""
    obs.recording_file.write_bytes(b"mp4")
    return str(obs.recording_file)


def video_written_before_the_start(obs) -> str:
    """Make OBS report a video of its own that was written before this recording began; return its path."""
    obs.recording_file.write_bytes(b"an earlier recording")
    written_at_s = FIXED_NOW.timestamp() - SECONDS_BEFORE_THE_START
    os.utime(obs.recording_file, (written_at_s, written_at_s))
    return str(obs.recording_file)


def discard_with_obs_reporting(supervisor, dependencies, report_the_last_recording, settle_the_obs_stop) -> list[str]:
    """Discard a video session whose OBS reports a last recording and settles its stop as given; return items left."""
    obs = dependencies.backends[0]
    obs.state = dataclasses.replace(obs.state, last_recording=report_the_last_recording(obs))
    settle_the_obs_stop(obs)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    status = read_status(supervisor._paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED
    return status.warnings


@pytest.mark.parametrize(
    ("confirm_the_stop", "expected_items_left"),
    [(confirm_the_obs_stop_by_its_report, [OBS_STILL_OPEN_SENTENCE]), (confirm_the_obs_stop_by_its_exit, [])],
    ids=["by-its-report", "by-its-exit"],
)
def test_a_confirmed_obs_stop_deletes_the_video_where_obs_wrote_it(
    paths, settings, laptop_graph, tmp_path, monkeypatch, confirm_the_stop, expected_items_left
) -> None:
    # OBS handed back no video, but its report says it stopped, or it closed: it writes nothing more, so the video it
    # reported, written since this recording began, is deleted where OBS wrote it.
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    moved_videos: list[Path] = []
    monkeypatch.setattr(
        obs_stop_module, "move_video_into_meeting_folder", lambda video_file, _folder: moved_videos.append(video_file)
    )
    items_left = discard_with_obs_reporting(supervisor, dependencies, report_this_recordings_video, confirm_the_stop)
    obs = dependencies.backends[0]
    assert not obs.recording_file.exists()
    assert moved_videos == []
    assert not folder.exists()
    assert items_left == expected_items_left
    expected_summary = "Discarded, with problems" if expected_items_left else "Recording discarded"
    assert final_notification(dependencies)["summary"] == expected_summary


def test_an_unconfirmed_obs_stop_names_the_video_and_keeps_it(paths, settings, laptop_graph, tmp_path) -> None:
    # OBS neither confirmed the stop nor closed: it may still be writing its file, so it is named and kept.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    items_left = discard_with_obs_reporting(
        supervisor, dependencies, report_this_recordings_video, leave_the_obs_stop_unconfirmed
    )
    obs = dependencies.backends[0]
    assert items_left == [f"OBS may still be recording. Close it, then delete {obs.recording_file}."]
    assert final_notification(dependencies)["summary"] == "Discarded, with problems"
    assert obs.recording_file.read_bytes() == b"mp4"


REPORTS_WITHOUT_THIS_RECORDINGS_VIDEO = pytest.mark.parametrize(
    "report_the_last_recording", [lambda _obs: "", video_written_before_the_start], ids=["none", "an-earlier-one"]
)


@REPORTS_WITHOUT_THIS_RECORDINGS_VIDEO
def test_an_unconfirmed_obs_stop_without_this_recordings_video_is_never_clean(
    paths, settings, laptop_graph, tmp_path, report_the_last_recording
) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    items_left = discard_with_obs_reporting(
        supervisor, dependencies, report_the_last_recording, leave_the_obs_stop_unconfirmed
    )
    assert items_left == [
        "OBS may still be recording. Close it now.",
        f"No video file was found; look in {settings.recordings_dir}.",
    ]
    assert final_notification(dependencies)["summary"] == "Discarded, with problems"
    obs = dependencies.backends[0]
    assert obs.state is not None
    if obs.state.last_recording:
        assert obs.recording_file.read_bytes() == b"an earlier recording"  # not this recording's, so not touched


@REPORTS_WITHOUT_THIS_RECORDINGS_VIDEO
@pytest.mark.parametrize(
    ("confirm_the_stop", "items_after_the_missing_video"),
    [(confirm_the_obs_stop_by_its_report, [OBS_STILL_OPEN_SENTENCE]), (confirm_the_obs_stop_by_its_exit, [])],
    ids=["by-its-report", "by-its-exit"],
)
def test_a_confirmed_obs_stop_without_this_recordings_video_says_where_to_look(
    paths, settings, laptop_graph, tmp_path, report_the_last_recording, confirm_the_stop, items_after_the_missing_video
) -> None:
    # OBS has stopped, so it is not said to be recording; but its video is unknown, so the discard is not clean.
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    items_left = discard_with_obs_reporting(supervisor, dependencies, report_the_last_recording, confirm_the_stop)
    no_video_sentence = f"No video file was found; look in {settings.recordings_dir}."
    assert items_left == [no_video_sentence, *items_after_the_missing_video]
    assert final_notification(dependencies)["summary"] == "Discarded, with problems"
    obs = dependencies.backends[0]
    assert obs.state is not None
    if obs.state.last_recording:
        assert obs.recording_file.read_bytes() == b"an earlier recording"  # not this recording's, so not touched


def obs_that_starts_recording_after_the_start_gave_up(dependencies, *, reports_its_video: bool, exits: bool) -> None:
    """Make OBS begin recording only after the start stopped waiting for it, gave the video up and closed OBS.

    Parameters
    ----------
    dependencies
        The session's fake dependencies, whose OBS factory is wrapped.
    reports_its_video
        Whether OBS's report names the video it began.
    exits
        Whether OBS exits when the start closes it.
    """
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_starts_too_late(sleep):
        obs = make_obs_backend(sleep)

        def start_recording_too_late(desktop_device: str, mic_device: str) -> None:
            obs.events.append(f"obs.start:{desktop_device}|{mic_device}")
            obs.recording_file.write_bytes(b"mp4")
            last_recording = str(obs.recording_file) if reports_its_video else ""
            written_at = int(FIXED_NOW.timestamp())
            obs.state = ObsScriptState(True, 1, True, True, last_recording, "", written_at)
            raise ObsUnavailableError("OBS did not start recording within 10 s")

        def shut_down() -> bool:
            obs.events.append("obs.shutdown")
            if exits:
                # Its exit ends the recording, and the control script reports it as stopped.
                obs.state = dataclasses.replace(obs.state, recording=False, started_by_duotape=False)
            return exits

        obs.start_recording = start_recording_too_late
        obs.shutdown = shut_down
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_starts_too_late


def items_left_by_a_late_obs(video: Path, recordings_dir: Path, *, reports_its_video: bool, exits: bool) -> list[str]:
    """Return what a discard leaves when OBS began too late: its video, unless OBS exited and named it."""
    if reports_its_video and exits:
        return []
    if reports_its_video:
        return [f"OBS may still be recording. Close it, then delete {video}."]
    no_video_sentence = f"No video file was found; look in {recordings_dir}."
    return [no_video_sentence] if exits else ["OBS may still be recording. Close it now.", no_video_sentence]


@pytest.mark.parametrize(
    ("reports_its_video", "exits"),
    [(True, True), (True, False), (False, True), (False, False)],
    ids=["names-it-and-exits", "names-it-and-stays-open", "names-nothing-and-exits", "names-nothing-and-stays-open"],
)
def test_a_discard_finds_the_video_of_an_obs_that_began_too_late(
    paths, settings, laptop_graph, tmp_path, reports_its_video, exits
) -> None:
    # The start gave up waiting for OBS and closed it, but OBS had begun recording: a short video may be on disk.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=reports_its_video, exits=exits)
    supervisor.start()
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    video = dependencies.backends[0].recording_file
    expected_items_left = items_left_by_a_late_obs(
        video, settings.recordings_dir, reports_its_video=reports_its_video, exits=exits
    )
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == expected_items_left
    # Deleted only when OBS named it and had exited; otherwise it is kept (and named when OBS named it).
    assert video.exists() == bool(expected_items_left)


@pytest.mark.parametrize(
    ("reports_its_video", "exits", "names_the_video"),
    [(True, True, True), (True, False, True), (False, True, False), (False, False, False)],
    ids=["names-it-and-exits", "names-it-and-stays-open", "names-nothing-and-exits", "names-nothing-and-stays-open"],
)
def test_the_question_after_a_late_obs_start_names_the_video_whenever_obs_named_one(
    paths, settings, laptop_graph, tmp_path, reports_its_video, exits, names_the_video
) -> None:
    # The recording went on as audio only, but OBS may have begun after the start gave it up. The question must never
    # name less than is deleted: the video OBS named as the start closed it is deleted after an exit, and also, for an
    # OBS that stayed open, once it has stopped writing it by the end, which the question cannot know yet.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=reports_its_video, exits=exits)
    supervisor.start()
    supervisor.on_menu_item(DISCARD_ITEM_ID)
    question = dependencies.notifier.showing["discard-question"]
    contents = "the audio and the screen video" if names_the_video else "the audio"
    what_will_be_deleted = f"Everything recorded since 15:00 will be deleted: {contents}."
    assert question["body"].startswith(what_will_be_deleted)


@pytest.mark.parametrize("reports_its_video", [True, False], ids=["it-named-its-video", "it-named-nothing"])
def test_a_report_written_after_a_given_up_obs_exited_is_never_used(
    paths, settings, laptop_graph, tmp_path, reports_its_video
) -> None:
    # Told the video is unavailable, the user records the screen in an OBS of their own, which loads the same control
    # script and so rewrites its report: that recording is theirs, and a discard neither deletes nor names it.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=reports_its_video, exits=True)
    supervisor.start()
    obs = dependencies.backends[0]
    users_own_recording = obs.recording_file.with_name("my own screen recording.mkv")
    users_own_recording.write_bytes(b"mkv")
    assert obs.state is not None
    obs.state = dataclasses.replace(obs.state, recording=False, last_recording=str(users_own_recording))
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    assert users_own_recording.exists()
    status = read_status(paths.status_file)
    assert status is not None
    # The video the given-up OBS named as it exited is deleted; with none named, the end says where to look.
    assert obs.recording_file.exists() is not reports_its_video
    no_video_sentence = f"No video file was found; look in {settings.recordings_dir}."
    assert status.warnings == ([] if reports_its_video else [no_video_sentence])


# What the control script reports when OBS was recording already as the start came (duotape-control.lua).
OBS_ALREADY_RECORDING_ERROR = "OBS was already recording"
# A recording someone else made in OBS since this one began, which a refusing OBS's report names.
RECORDING_MADE_BY_HAND_NAME = "recorded by hand.mkv"
RECORDING_MADE_BY_HAND_CONTENT = b"mkv"


def recording_made_by_hand(dependencies) -> Path:
    """Return the path of the recording a refusing OBS's report names (see ``obs_that_refuses_to_record``)."""
    return dependencies.backends[0].recording_file.with_name(RECORDING_MADE_BY_HAND_NAME)


def obs_that_refuses_to_record(dependencies, *, exits: bool, is_recording_by_hand_running: bool = True) -> None:
    """Make the control script refuse the start without asking OBS to record, as it does when OBS was already recording.

    Its report names a recording someone else made since this one began: never this recording's.

    Parameters
    ----------
    dependencies
        The session's fake dependencies, whose OBS factory is wrapped.
    exits
        Whether OBS exits when the start closes it.
    is_recording_by_hand_running
        Whether the recording OBS was already making still runs once the start has closed OBS, or has ended.
    """
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_refuses(sleep):
        obs = make_obs_backend(sleep)

        def refuse_to_record(desktop_device: str, mic_device: str) -> None:
            obs.events.append(f"obs.start:{desktop_device}|{mic_device}")
            others_recording = obs.recording_file.with_name(RECORDING_MADE_BY_HAND_NAME)
            others_recording.write_bytes(RECORDING_MADE_BY_HAND_CONTENT)
            written_at = int(FIXED_NOW.timestamp())
            obs.state = ObsScriptState(
                True, 1, True, False, str(others_recording), OBS_ALREADY_RECORDING_ERROR, written_at
            )
            raise ObsRefusedError(f"OBS refused to record: {OBS_ALREADY_RECORDING_ERROR}")

        def shut_down() -> bool:
            obs.events.append("obs.shutdown")
            if not is_recording_by_hand_running:
                obs.state = dataclasses.replace(obs.state, recording=False)
            return exits

        obs.start_recording = refuse_to_record
        obs.shutdown = shut_down
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_refuses


# Whether OBS exits as the start closes it, and whether the recording made in it by hand still runs then.
REFUSING_OBS_ENDS = pytest.mark.parametrize(
    ("exits", "is_recording_by_hand_running", "expected_problems"),
    [(True, True, []), (False, True, []), (False, False, [OBS_STILL_OPEN_SENTENCE])],
    ids=["obs-exits", "obs-stays-open-recording-by-hand", "obs-stays-open-after-the-recording-by-hand"],
)


@REFUSING_OBS_ENDS
def test_a_discard_after_obs_refused_to_record_looks_for_no_video(
    paths, settings, laptop_graph, tmp_path, exits, is_recording_by_hand_running, expected_problems
) -> None:
    # The control script refused without asking OBS to record, so OBS holds nothing of this recording: no video of
    # OBS's is deleted or named, and OBS is not said to be recording. An OBS that will not close is named all the same,
    # since it keeps the microphone in use, but not while someone records in it by hand: it may be the user's own.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_refuses_to_record(dependencies, exits=exits, is_recording_by_hand_running=is_recording_by_hand_running)
    supervisor.start()
    folder = supervisor._folder
    assert folder is not None
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == expected_problems
    expected_summary = "Discarded, with problems" if expected_problems else "Recording discarded"
    assert final_notification(dependencies)["summary"] == expected_summary
    assert recording_made_by_hand(dependencies).read_bytes() == RECORDING_MADE_BY_HAND_CONTENT
    assert not folder.exists()


@REFUSING_OBS_ENDS
def test_a_save_after_obs_refused_to_record_names_only_an_obs_left_open(
    paths, settings, laptop_graph, tmp_path, exits, is_recording_by_hand_running, expected_problems
) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_refuses_to_record(dependencies, exits=exits, is_recording_by_hand_running=is_recording_by_hand_running)
    supervisor.start()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert status.warnings == expected_problems
    expected_summary = "Saved 00:01, with problems" if expected_problems else "Saved 00:01"
    assert final_notification(dependencies)["summary"] == expected_summary
    folder = Path(status.folder)
    assert not (folder / f"{folder.name}.mp4").exists()  # what OBS's report names is not this recording's
    assert recording_made_by_hand(dependencies).read_bytes() == RECORDING_MADE_BY_HAND_CONTENT


def obs_that_stays_open(dependencies) -> None:
    """Make OBS not exit when it is asked to close."""
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_stays_open(sleep):
        obs = make_obs_backend(sleep)

        def shut_down_without_exiting() -> bool:
            obs.events.append("obs.shutdown")
            return False

        obs.shutdown = shut_down_without_exiting
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_stays_open


def stop_by_key_while_obs_loads(supervisor, _dependencies) -> None:
    supervisor._remember_stop_signal(signal.SIGINT, None)


@pytest.mark.parametrize(
    ("stop_while_obs_loads", "expected_summary"),
    [(stop_by_key_while_obs_loads, "Saved 00:01, with problems"), (discard_from_the_tray, "Discarded, with problems")],
    ids=["save", "discard"],
)
def test_an_obs_that_will_not_close_after_a_stop_while_it_loaded_is_named(
    paths, settings, laptop_graph, tmp_path, stop_while_obs_loads, expected_summary
) -> None:
    # The stop came before OBS was asked to record, so it recorded nothing; but an open OBS keeps the microphone in use.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    run_while_obs_loads(dependencies, lambda: stop_while_obs_loads(supervisor, dependencies))
    obs_that_stays_open(dependencies)
    supervisor.start()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == [OBS_STILL_OPEN_SENTENCE]
    assert final_notification(dependencies)["summary"] == expected_summary


def leave_obs_as_it_is(_supervisor, _dependencies) -> None:
    """Change nothing: OBS loads and records as asked (or, in audio mode, is never started)."""


def give_obs_up_after_it_began_too_late(_supervisor, dependencies) -> None:
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=True)


def have_obs_refuse_to_record(_supervisor, dependencies) -> None:
    obs_that_refuses_to_record(dependencies, exits=True)


def stop_by_key_once_obs_has_loaded(supervisor, dependencies) -> None:
    run_while_obs_loads(dependencies, lambda: stop_by_key_while_obs_loads(supervisor, dependencies))


@pytest.mark.parametrize(
    ("mode", "prepare_the_start", "expected_is_obs_asked_to_record"),
    [
        ("video", leave_obs_as_it_is, True),
        ("video", give_obs_up_after_it_began_too_late, True),
        ("video", have_obs_refuse_to_record, False),
        ("video", stop_by_key_once_obs_has_loaded, False),
        ("audio", leave_obs_as_it_is, False),
    ],
    ids=["video", "given-up-after-a-late-start", "refused", "stopped-while-obs-loaded", "audio-only"],
)
def test_the_status_says_whether_obs_was_asked_to_record(
    paths, settings, laptop_graph, tmp_path, mode, prepare_the_start, expected_is_obs_asked_to_record
) -> None:
    # Once the start gives the video up the status says audio, yet OBS may have begun late: after a crash, the
    # after-session step learns only from this that it must look at OBS.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode=mode)
    prepare_the_start(supervisor, dependencies)
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None and status.is_obs_asked_to_record is expected_is_obs_asked_to_record


def test_the_status_says_obs_is_asked_to_record_before_it_is(paths, settings, laptop_graph, tmp_path) -> None:
    # A crash while OBS starts recording must already find it on disk.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    make_obs_backend = dependencies.make_obs_backend
    flags_on_disk_at_the_ask: list[bool] = []

    def make_obs_backend_reading_the_status_at_the_ask(sleep):
        obs = make_obs_backend(sleep)
        start_recording = obs.start_recording

        def start_recording_after_reading_the_status(desktop_device: str, mic_device: str) -> None:
            status = read_status(paths.status_file)
            assert status is not None
            flags_on_disk_at_the_ask.append(status.is_obs_asked_to_record)
            start_recording(desktop_device, mic_device)

        obs.start_recording = start_recording_after_reading_the_status
        return obs

    dependencies.make_obs_backend = make_obs_backend_reading_the_status_at_the_ask
    supervisor.start()
    assert flags_on_disk_at_the_ask == [True]


def obs_that_names_the_video_it_began_too_late(dependencies, *, exits: bool) -> None:
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=exits)


def obs_that_refuses_to_record_and_whose_recording_by_hand_ends(dependencies, *, exits: bool) -> None:
    obs_that_refuses_to_record(dependencies, exits=exits, is_recording_by_hand_running=False)


def write_the_obs_report(paths: RuntimePaths, state: ObsScriptState) -> None:
    """Write OBS's report where the control script writes it, for the after-session step to read."""
    paths.obs_state_file.parent.mkdir(parents=True, exist_ok=True)
    paths.obs_state_file.write_text(json.dumps(dataclasses.asdict(state)), encoding="utf-8")


CRASHED_DISCARD_SENTENCE = "duotape stopped in the middle of the discard."
NO_VIDEO_FILE_AFTER_A_CRASH_SENTENCE = "No video file was found; look in the folder OBS records to."
OBS_MAY_BE_RECORDING_SENTENCE = "OBS may still be recording. Close it now."


@pytest.mark.parametrize(
    ("make_obs_fail", "is_obs_gone_after_closing", "expected_notice"),
    [
        (
            obs_that_names_the_video_it_began_too_late,
            True,
            ("Discarded, with problems", f"{CRASHED_DISCARD_SENTENCE}\n{NO_VIDEO_FILE_AFTER_A_CRASH_SENTENCE}"),
        ),
        (
            obs_that_names_the_video_it_began_too_late,
            False,
            (
                "Discarded, with problems",
                f"{CRASHED_DISCARD_SENTENCE}\n{OBS_MAY_BE_RECORDING_SENTENCE}\n{NO_VIDEO_FILE_AFTER_A_CRASH_SENTENCE}",
            ),
        ),
        # The recording OBS was already making has ended, so closing OBS is not refused, and no OBS is left.
        (
            obs_that_refuses_to_record_and_whose_recording_by_hand_ends,
            True,
            ("Recording discarded", "Nothing was saved."),
        ),
        # Someone still records by hand in the OBS that refreshes the report, which may be their own: it is not named.
        (obs_that_refuses_to_record, False, ("Recording discarded", "Nothing was saved.")),
        (
            obs_that_refuses_to_record_and_whose_recording_by_hand_ends,
            False,
            ("Discarded, with problems", f"{CRASHED_DISCARD_SENTENCE}\n{OBS_STILL_OPEN_SENTENCE}"),
        ),
    ],
    ids=[
        "late-start-obs-gone",
        "late-start-obs-left",
        "refused-obs-gone",
        "refused-obs-left-recording-by-hand",
        "refused-obs-left-after-the-recording-by-hand",
    ],
)
def test_a_discard_that_crashed_after_the_video_was_given_up_is_finished_by_its_status(
    paths, settings, laptop_graph, tmp_path, make_obs_fail, is_obs_gone_after_closing, expected_notice
) -> None:
    # The supervisor dies once the discard is written, before its stop. The after-session step knows the session only
    # by its status, which says audio once the start has given the video up; OBS's report may be someone else's.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    make_obs_fail(dependencies, exits=is_obs_gone_after_closing)
    supervisor.start()
    folder = supervisor._folder
    assert folder is not None
    discard_from_the_tray(supervisor, dependencies)
    assert dependencies.backends[0].state is not None
    write_the_obs_report(paths, dependencies.backends[0].state)
    files_obs_wrote = sorted(path.name for path in settings.recordings_dir.iterdir() if path.is_file())
    notices: list[tuple[str, str]] = []

    def notify(summary: str, body: str, *_urgency: object, **_options: object) -> None:
        notices.append((summary, body))

    crashed_video = CrashedVideo(paths, close_obs=lambda: is_obs_gone_after_closing, wall_clock=FIXED_NOW.timestamp)
    run_after_session(paths, environment={}, crashed_video=crashed_video, notify=notify)
    assert notices == [expected_notice]
    assert not folder.exists()
    # Neither the late video, which no trusted report named, nor someone else's recording is deleted.
    assert sorted(path.name for path in settings.recordings_dir.iterdir() if path.is_file()) == files_obs_wrote
    assert files_obs_wrote


def crash_after_a_late_obs_start(paths, settings, laptop_graph, tmp_path, *, exits: bool) -> tuple[Path, Path]:
    """Start a video recording whose OBS begins too late and names its video, then let the supervisor die.

    Parameters
    ----------
    exits
        Whether OBS exits when the start closes it.

    Returns
    -------
    tuple
        The meeting folder, and the late clip where OBS wrote it.
    """
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=exits)
    supervisor.start()
    obs = dependencies.backends[0]
    assert obs.state is not None
    write_the_obs_report(paths, obs.state)
    assert supervisor._folder is not None
    return supervisor._folder, obs.recording_file


def notices_after_the_crash(paths, *, is_obs_gone_after_closing: bool = True) -> list[tuple[str, str]]:
    """Run the after-session step of a crashed session; return the notices it gave as (summary, body)."""
    notices: list[tuple[str, str]] = []

    def notify(summary: str, body: str, *_urgency: object, **_options: object) -> None:
        notices.append((summary, body))

    crashed_video = CrashedVideo(paths, close_obs=lambda: is_obs_gone_after_closing, wall_clock=FIXED_NOW.timestamp)
    run_after_session(paths, environment={}, crashed_video=crashed_video, notify=notify)
    return notices


def plain_crash_notice(folder: Path) -> tuple[str, str]:
    """Return the notice of a crash whose recording is all in its meeting folder."""
    body = f"duotape exited before saving cleanly. What was recorded is in {folder}."
    return ("Recording stopped unexpectedly", body)


def test_the_status_keeps_the_late_clip_a_given_up_obs_named(paths, settings, laptop_graph, tmp_path) -> None:
    # Written as the start closes OBS, and kept by every status write after it, so that a crash does not lose it.
    _folder, late_clip = crash_after_a_late_obs_start(paths, settings, laptop_graph, tmp_path, exits=True)
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.phase, status.mode) == (SessionPhase.RECORDING, "audio")
    assert status.late_video_file == str(late_clip)
    saved_status = json.loads(paths.status_file.read_text(encoding="utf-8"))
    assert saved_status["late_video_file"] == str(late_clip)


@pytest.mark.parametrize("exits", [True, False], ids=["obs-exited", "obs-stayed-open"])
def test_a_crash_after_a_late_obs_start_renames_its_clip_into_the_meeting_folder(
    paths, settings, laptop_graph, tmp_path, exits
) -> None:
    # The status names the clip the start noted as it closed OBS, so the after-session step moves it like a video
    # session's video: by a rename only, whether or not OBS exited then. The notice is the plain one.
    folder, late_clip = crash_after_a_late_obs_start(paths, settings, laptop_graph, tmp_path, exits=exits)
    clip_inode = late_clip.stat().st_ino
    notices = notices_after_the_crash(paths, is_obs_gone_after_closing=exits)
    assert notices == [plain_crash_notice(folder)]
    assert meeting_video_of(folder).read_bytes() == b"mp4"
    assert meeting_video_of(folder).stat().st_ino == clip_inode
    assert not late_clip.exists()


def test_a_crash_names_a_late_clip_it_cannot_rename(paths, settings, laptop_graph, tmp_path, monkeypatch) -> None:
    folder, late_clip = crash_after_a_late_obs_start(paths, settings, laptop_graph, tmp_path, exits=True)
    monkeypatch.setattr(crash_recovery_module, "rename_video_into_meeting_folder", lambda _video_file, _folder: None)
    notices = notices_after_the_crash(paths)
    summary, body = plain_crash_notice(folder)
    assert notices == [(summary, f"{body} The screen video is still at {late_clip}.")]
    assert late_clip.read_bytes() == b"mp4"
    assert not meeting_video_of(folder).exists()


def test_a_crash_names_nothing_of_a_late_clip_deleted_since(paths, settings, laptop_graph, tmp_path) -> None:
    folder, late_clip = crash_after_a_late_obs_start(paths, settings, laptop_graph, tmp_path, exits=True)
    late_clip.unlink()
    assert notices_after_the_crash(paths) == [plain_crash_notice(folder)]
    assert not meeting_video_of(folder).exists()


def test_a_status_written_before_the_late_clip_was_kept_crashes_as_before(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # A status file the installed version wrote has no late clip: it loads, and the crash moves nothing of OBS's.
    folder, late_clip = crash_after_a_late_obs_start(paths, settings, laptop_graph, tmp_path, exits=True)
    saved_status = json.loads(paths.status_file.read_text(encoding="utf-8"))
    del saved_status["late_video_file"]
    paths.status_file.write_text(json.dumps(saved_status), encoding="utf-8")
    status = read_status(paths.status_file)
    assert status is not None and status.late_video_file == ""
    assert notices_after_the_crash(paths) == [plain_crash_notice(folder)]
    assert late_clip.read_bytes() == b"mp4"
    assert not meeting_video_of(folder).exists()


def test_a_crash_during_the_stop_renames_the_late_clip_into_the_meeting_folder(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The supervisor dies after it wrote "stopping", before its save collected the clip.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=True)
    supervisor.start()
    assert supervisor._status is not None
    supervisor._status.phase = SessionPhase.STOPPING
    supervisor._write_status()
    folder = supervisor._folder
    assert folder is not None
    late_clip = dependencies.backends[0].recording_file
    clip_inode = late_clip.stat().st_ino
    assert notices_after_the_crash(paths) == [plain_crash_notice(folder)]
    assert meeting_video_of(folder).read_bytes() == b"mp4"
    assert meeting_video_of(folder).stat().st_ino == clip_inode
    assert not late_clip.exists()


def test_a_discard_confirmed_while_the_given_up_obs_closes_keeps_the_late_clip_in_the_status(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The discard replaces the status with a copy while the close waits: the late clip goes into the copy.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=True)
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_discarded_while_it_closes(sleep):
        obs = make_obs_backend(sleep)
        shut_down = obs.shutdown

        def shut_down_while_a_discard_is_confirmed() -> bool:
            discard_from_the_tray(supervisor, dependencies)
            return shut_down()

        obs.shutdown = shut_down_while_a_discard_is_confirmed
        return obs

    dependencies.make_obs_backend = make_obs_backend_discarded_while_it_closes
    supervisor.start_or_fail()
    status = read_status(paths.status_file)
    assert status is not None and status.is_discard_requested
    assert status.late_video_file == str(dependencies.backends[0].recording_file)


def test_a_failed_status_write_after_the_give_up_does_not_close_obs_twice(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # The write of the late clip fails (a full runtime folder, say), so the start fails. Its cleanup must not close
    # the given-up OBS a second time, nor read its report again for a video.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=False)
    failed_writes: list[str] = []

    def write_status_failing_once_with_the_late_clip(path: Path, status: SessionStatus) -> None:
        if status.late_video_file and not failed_writes:
            failed_writes.append(status.late_video_file)
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        write_status(path, status)

    monkeypatch.setattr(session_module, "write_status", write_status_failing_once_with_the_late_clip)
    assert supervisor.start_or_fail() is False
    late_clip = dependencies.backends[0].recording_file
    assert failed_writes == [str(late_clip)]
    assert events.count("obs.shutdown") == 1
    assert supervisor._given_up_obs is not None
    assert supervisor._given_up_obs.video_at_close == late_clip


def meeting_video_of(folder: Path) -> Path:
    """Return where a save puts the meeting's video: in its folder, under the folder's name."""
    return folder / f"{folder.name}.mp4"


def save_after_a_late_obs_start(paths, settings, laptop_graph, tmp_path, *, exits: bool, confirms_the_stop: bool):
    """Start a video recording whose OBS begins too late and names its video, then save it; return the status.

    Parameters
    ----------
    exits
        Whether OBS exits when the start closes it.
    confirms_the_stop
        Whether OBS's fresh report says, by the save, that it no longer records (the control script stops a late
        recording once no heartbeat comes).
    """
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=exits)
    supervisor.start()
    obs = dependencies.backends[0]
    if confirms_the_stop:
        assert obs.state is not None
        obs.state = dataclasses.replace(obs.state, recording=False)
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    return status, dependencies


def test_the_save_collects_the_video_a_given_up_obs_named_as_it_exited(paths, settings, laptop_graph, tmp_path) -> None:
    # OBS began after the start stopped waiting for it, then exited when the start closed it: its short video is
    # finished and this recording's, so it is moved into the meeting folder like any video.
    status, dependencies = save_after_a_late_obs_start(
        paths, settings, laptop_graph, tmp_path, exits=True, confirms_the_stop=False
    )
    folder = Path(status.folder)
    assert meeting_video_of(folder).read_bytes() == b"mp4"
    assert not dependencies.backends[0].recording_file.exists()
    assert status.warnings == []
    assert final_notification(dependencies)["summary"] == "Saved 00:01"


def test_a_late_video_is_never_taken_for_the_recording(paths, settings, laptop_graph, tmp_path) -> None:
    # The audio file is missing, and the late video holds only the seconds OBS recorded after the start gave it up: it
    # is not the meeting. The end says the recording failed, and the video stays in the meeting folder, untranscribed.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=True)
    supervisor.start()
    folder = supervisor._folder
    assert folder is not None
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED
    notification = final_notification(dependencies)
    assert (notification["summary"], notification["body"]) == ("Recording failed: no audio was saved", str(folder))
    assert meeting_video_of(folder).read_bytes() == b"mp4"
    assert not any(event.startswith("transcribe:") for event in events)


def test_the_save_names_a_late_video_it_cannot_move(paths, settings, laptop_graph, tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(obs_stop_module, "move_video_into_meeting_folder", lambda _video_file, _folder: None)
    status, dependencies = save_after_a_late_obs_start(
        paths, settings, laptop_graph, tmp_path, exits=True, confirms_the_stop=False
    )
    late_video = dependencies.backends[0].recording_file
    assert status.warnings == [f"The video could not be moved; it is still at {late_video}."]
    assert final_notification(dependencies)["summary"] == "Saved 00:01, with problems"
    assert late_video.read_bytes() == b"mp4"


@pytest.mark.parametrize(
    ("confirms_the_stop", "obs_sentence"),
    [(True, OBS_STILL_OPEN_SENTENCE), (False, OBS_MAY_BE_RECORDING_SENTENCE)],
    ids=["stop-confirmed", "stop-unconfirmed"],
)
def test_the_save_moves_the_late_video_of_an_obs_left_open_and_names_that_obs(
    paths, settings, laptop_graph, tmp_path, confirms_the_stop, obs_sentence
) -> None:
    # OBS did not exit, so it may hold its file: the video its report names now is renamed into the meeting folder (a
    # rename is safe while OBS has the file open), and the end says OBS is open, or that it may still be recording.
    status, dependencies = save_after_a_late_obs_start(
        paths, settings, laptop_graph, tmp_path, exits=False, confirms_the_stop=confirms_the_stop
    )
    assert meeting_video_of(Path(status.folder)).read_bytes() == b"mp4"
    assert not dependencies.backends[0].recording_file.exists()
    assert status.warnings == [obs_sentence]
    notification = final_notification(dependencies)
    assert notification["summary"] == "Saved 00:01, with problems"
    assert notification["body"].splitlines()[0] == obs_sentence


def test_the_late_video_of_an_obs_left_open_is_never_copied(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # Across filesystems a move is a copy, which could catch a file OBS still writes: the video stays, and is named.
    def rename_across_filesystems(_source, _target) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    monkeypatch.setattr(os, "rename", rename_across_filesystems)
    status, dependencies = save_after_a_late_obs_start(
        paths, settings, laptop_graph, tmp_path, exits=False, confirms_the_stop=True
    )
    late_video = dependencies.backends[0].recording_file
    assert status.warnings == [OBS_STILL_OPEN_SENTENCE, f"The video could not be moved; it is still at {late_video}."]
    assert late_video.read_bytes() == b"mp4"
    assert not meeting_video_of(Path(status.folder)).exists()


def test_a_given_up_obs_that_may_still_be_recording_is_said_before_the_problems_carried_from_the_recording(
    paths, settings, laptop_graph, tmp_path, monkeypatch
) -> None:
    # As for the session's OBS: "OBS may still be recording" goes ahead of the problems found before the video step,
    # and the late video that could not be moved is named after them.
    def rename_across_filesystems(_source, _target) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=False)
    supervisor.start()
    recorder = dependencies.recorders[0]
    recorder.alive = False
    recorder.exit_code = 1
    supervisor.check_health(elapsed_s=60)
    monkeypatch.setattr(os, "rename", rename_across_filesystems)
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None
    late_video = dependencies.backends[0].recording_file
    late_video_not_moved_sentence = f"The video could not be moved; it is still at {late_video}."
    # With the video given up and the recorder stopped, nothing records any more, so duotape ends the session itself.
    expected_problems = [
        OBS_MAY_BE_RECORDING_SENTENCE,
        "duotape stopped the session by itself: nothing was being recorded any more.",
        CARRIED_RECORDER_STOPPED_SENTENCE,
        late_video_not_moved_sentence,
        "The audio recorder exited with an error (code 1); the audio may have stopped early.",
    ]
    assert status.warnings == expected_problems


def obs_that_never_starts_recording(dependencies, *, exits: bool) -> None:
    """Make OBS never begin the recording the start asked for, so the start gives it up with no video anywhere.

    Parameters
    ----------
    dependencies
        The session's fake dependencies, whose OBS factory is wrapped.
    exits
        Whether OBS exits when the start closes it.
    """
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_never_records(sleep):
        obs = make_obs_backend(sleep)

        def start_recording_that_never_begins(desktop_device: str, mic_device: str) -> None:
            obs.events.append(f"obs.start:{desktop_device}|{mic_device}")
            obs.state = ObsScriptState(True, 1, False, False, "", "", int(FIXED_NOW.timestamp()))
            raise ObsUnavailableError("OBS did not start recording within 10 s")

        def shut_down() -> bool:
            obs.events.append("obs.shutdown")
            return exits

        obs.start_recording = start_recording_that_never_begins
        obs.shutdown = shut_down
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_never_records


@pytest.mark.parametrize(
    ("exits", "expected_problems"),
    [(True, []), (False, [OBS_STILL_OPEN_SENTENCE])],
    ids=["obs-exits", "obs-stays-open"],
)
def test_a_save_after_a_give_up_without_a_video_names_only_an_obs_left_open(
    paths, settings, laptop_graph, tmp_path, exits, expected_problems
) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_never_starts_recording(dependencies, exits=exits)
    supervisor.start()
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert status.warnings == expected_problems
    expected_summary = "Saved 00:01, with problems" if expected_problems else "Saved 00:01"
    assert final_notification(dependencies)["summary"] == expected_summary
    assert not meeting_video_of(Path(status.folder)).exists()


def test_the_save_never_collects_a_recording_reported_after_the_given_up_obs_exited(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # Told the video is unavailable, the user records the screen in an OBS of their own, which rewrites the shared
    # report: that recording is theirs, and the save neither moves nor names it.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=False, exits=True)
    supervisor.start()
    obs = dependencies.backends[0]
    users_own_recording = obs.recording_file.with_name("my own screen recording.mkv")
    users_own_recording.write_bytes(b"mkv")
    assert obs.state is not None
    obs.state = dataclasses.replace(obs.state, recording=False, last_recording=str(users_own_recording))
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == []
    assert users_own_recording.read_bytes() == b"mkv"
    assert not meeting_video_of(Path(status.folder)).exists()


USERS_OWN_RECORDING_CONTENT = b"mkv"


def report_a_recording_made_by_hand(dependencies, *, is_running: bool) -> Path:
    """Make OBS's shared report name a screen recording the user made by hand since this one began; return its path.

    Parameters
    ----------
    dependencies
        The session's fake dependencies, whose first OBS backend holds the report.
    is_running
        Whether that recording still runs, or has ended.
    """
    obs = dependencies.backends[0]
    users_own_recording = obs.recording_file.with_name("my own screen recording.mkv")
    users_own_recording.write_bytes(USERS_OWN_RECORDING_CONTENT)
    obs.state = dataclasses.replace(
        obs.state, recording=is_running, started_by_duotape=False, last_recording=str(users_own_recording)
    )
    return users_own_recording


@pytest.mark.parametrize(
    ("is_running", "expected_problems"),
    [(True, []), (False, [OBS_STILL_OPEN_SENTENCE])],
    ids=["recording-by-hand-running", "recording-by-hand-finished"],
)
def test_the_save_never_collects_a_recording_by_hand_reported_after_a_given_up_obs_stayed_open(
    paths, settings, laptop_graph, tmp_path, is_running, expected_problems
) -> None:
    # The given-up OBS did not exit and named nothing as the start closed it. Told the video is unavailable, the user
    # records the screen by hand, and the shared report then names that recording: it is theirs, so the save neither
    # moves nor names it. While it runs, no OBS is named either: the OBS recording it may be the user's own.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=False, exits=False)
    supervisor.start()
    users_own_recording = report_a_recording_made_by_hand(dependencies, is_running=is_running)
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert status.warnings == expected_problems
    assert users_own_recording.read_bytes() == USERS_OWN_RECORDING_CONTENT
    assert not meeting_video_of(Path(status.folder)).exists()


@pytest.mark.parametrize(
    ("is_running", "says_obs_may_be_recording"),
    [(True, False), (False, True)],
    ids=["recording-by-hand-running", "recording-by-hand-finished"],
)
def test_a_discard_never_names_a_recording_by_hand_reported_after_a_given_up_obs_stayed_open(
    paths, settings, laptop_graph, tmp_path, is_running, says_obs_may_be_recording
) -> None:
    # As for the save: only what the given-up OBS named as the start closed it is this recording's, and it named
    # nothing. That OBS did not exit, so it may have recorded: the end says where to look, but names no file. It says
    # that OBS may still be recording only once the recording by hand has ended: while one runs, OBS records nothing
    # of duotape's (it records one thing at a time), and the OBS recording it may be the user's own.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=False, exits=False)
    supervisor.start()
    users_own_recording = report_a_recording_made_by_hand(dependencies, is_running=is_running)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    status = read_status(paths.status_file)
    no_video_sentence = f"No video file was found; look in {settings.recordings_dir}."
    expected_problems = [OBS_MAY_BE_RECORDING_SENTENCE] if says_obs_may_be_recording else []
    assert status is not None and status.warnings == [*expected_problems, no_video_sentence]
    assert users_own_recording.read_bytes() == USERS_OWN_RECORDING_CONTENT


def test_a_discard_deletes_the_late_video_of_a_given_up_obs_while_a_recording_by_hand_runs_in_it(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The given-up OBS did not exit, but named its late video as the start closed it. Someone then records by hand in
    # it: OBS records one thing at a time, so duotape's clip is finished and is deleted, as after a confirmed stop.
    # Nothing is said of that OBS, as the save says nothing: the OBS refreshing the report may be the user's own.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=True, exits=False)
    supervisor.start()
    users_own_recording = report_a_recording_made_by_hand(dependencies, is_running=True)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == []
    assert final_notification(dependencies)["summary"] == "Recording discarded"
    assert not dependencies.backends[0].recording_file.exists()
    assert users_own_recording.read_bytes() == USERS_OWN_RECORDING_CONTENT


ONE_MINUTE_S = 60


def obs_exits_later_in_the_meeting(dependencies, *, has_left_its_unit: bool) -> None:
    """Make the given-up OBS's last report say it stopped, a minute before the end, too old to confirm the stop.

    Parameters
    ----------
    dependencies
        The session's fake dependencies, whose first OBS backend is the given-up OBS.
    has_left_its_unit
        Whether OBS has left duotape's unit: it exited later in the meeting, and nothing refreshes its report. When
        False, OBS still runs in the unit (which may read "failed") and its control script fell silent.
    """
    obs = dependencies.backends[0]
    written_a_minute_before_the_end = int(FIXED_NOW.timestamp()) - ONE_MINUTE_S
    obs.state = dataclasses.replace(obs.state, recording=False, written_at=written_a_minute_before_the_end)
    obs.has_left_its_unit = has_left_its_unit


LATE_OBS_ENDS = pytest.mark.parametrize(
    ("reports_its_video", "has_left_its_unit"),
    [(True, True), (False, True), (True, False), (False, False)],
    ids=[
        "names-it-left-its-unit",
        "names-nothing-left-its-unit",
        "names-it-still-in-its-unit",
        "names-nothing-still-in-its-unit",
    ],
)


@LATE_OBS_ENDS
def test_a_save_says_nothing_of_a_given_up_obs_that_left_its_unit_later_in_the_meeting(
    paths, settings, laptop_graph, tmp_path, reports_its_video, has_left_its_unit
) -> None:
    # OBS did not exit as the start closed it, but has since: its report is old because nothing refreshes it. Only
    # while it is still in its unit is it said to be recording, as before.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=reports_its_video, exits=False)
    supervisor.start()
    obs_exits_later_in_the_meeting(dependencies, has_left_its_unit=has_left_its_unit)
    supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert status.warnings == ([] if has_left_its_unit else [OBS_MAY_BE_RECORDING_SENTENCE])
    assert meeting_video_of(Path(status.folder)).exists() is reports_its_video


@LATE_OBS_ENDS
def test_a_discard_deletes_the_video_of_a_given_up_obs_that_left_its_unit_later_in_the_meeting(
    paths, settings, laptop_graph, tmp_path, reports_its_video, has_left_its_unit
) -> None:
    # Leaving its unit is an exit: the clip noted as the start closed OBS is deleted, and with none noted the end
    # only says where to look. While OBS is still in its unit, the end says what it said before.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    obs_that_starts_recording_after_the_start_gave_up(dependencies, reports_its_video=reports_its_video, exits=False)
    supervisor.start()
    obs_exits_later_in_the_meeting(dependencies, has_left_its_unit=has_left_its_unit)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    video = dependencies.backends[0].recording_file
    no_video_sentence = f"No video file was found; look in {settings.recordings_dir}."
    if has_left_its_unit:
        expected_items_left = [] if reports_its_video else [no_video_sentence]
    else:
        expected_items_left = items_left_by_a_late_obs(
            video, settings.recordings_dir, reports_its_video=reports_its_video, exits=False
        )
    status = read_status(paths.status_file)
    assert status is not None and status.warnings == expected_items_left
    is_video_deleted = has_left_its_unit and reports_its_video
    assert video.exists() is not is_video_deleted


def test_a_video_obs_names_only_as_it_closes_is_deleted(paths, settings, laptop_graph, tmp_path) -> None:
    # OBS's report may name its file only once the recording stops, which closing OBS does.
    supervisor, _events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    obs = dependencies.backends[0]
    obs.stop_recording = lambda: None
    shutdown = obs.shutdown

    def shut_down_naming_the_video() -> bool:
        obs.recording_file.write_bytes(b"mp4")
        assert obs.state is not None
        obs.state = dataclasses.replace(obs.state, recording=False, last_recording=str(obs.recording_file))
        return shutdown()

    obs.shutdown = shut_down_naming_the_video
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    assert not obs.recording_file.exists()
    assert final_notification(dependencies)["summary"] == "Recording discarded"


def test_a_discard_closes_obs_even_when_its_stop_fails(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")

    def stop_recording_that_fails() -> None:
        raise RuntimeError("the OBS unit vanished")

    dependencies.backends[0].stop_recording = stop_recording_that_fails
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    assert "obs.shutdown" in events
    end_notice = final_notification(dependencies)
    assert end_notice["summary"] == "Discarded, with problems"
    assert "Stopping the video failed" in end_notice["body"]


def test_a_discard_during_the_start_that_leaves_files_says_what(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    sleep = dependencies.sleep
    answers: list[str] = []

    def sleep_then_add_notes_and_discard_once(seconds: float) -> None:
        sleep(seconds)
        if not answers:
            assert supervisor._folder is not None
            (supervisor._folder / "notes.txt").write_text("agenda")
            answers.append(supervisor.on_discard_request(""))

    dependencies.sleep = sleep_then_add_notes_and_discard_once
    assert supervisor.start_or_fail() is False
    assert answers == ["discarding"]
    folder = supervisor._folder
    assert folder is not None
    files_kept_sentence = f"Your other files in {folder} were kept."
    end_notice = final_notification(dependencies)
    assert (end_notice["summary"], end_notice["body"]) == ("Discarded, with problems", files_kept_sentence)
    assert (end_notice["urgency"], end_notice["icon"]) == (Urgency.CRITICAL, ICON_WARNING)
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.phase, status.folder, status.warnings) == (
        SessionPhase.CANCELLED,
        str(folder),
        [files_kept_sentence],
    )
    assert not (folder / f"{folder.name}.mka").exists()


def test_a_tray_that_returns_while_discarding_shows_discarding(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    tray = dependencies.trays[0]
    discard_from_the_tray(supervisor, dependencies)
    tray.on_host_lost()
    assert dependencies.notifier.shown[-1]["summary"] == "Discarding…"
    assert dependencies.notifier.shown[-1]["urgency"] == Urgency.CRITICAL
    tray.on_host_returned()
    assert tray.states[-1] == ICON_WORKING
    assert tray.menu_labels[-1] == ["Discarding…", "", "Open this meeting's folder"]
    assert dependencies.notifier.shown[-1]["summary"] == "Discarding…"
    assert dependencies.notifier.shown[-1]["urgency"] != Urgency.CRITICAL


def test_a_discard_closes_the_warnings_and_reports_none_of_them(paths, settings, laptop_graph, tmp_path) -> None:
    # A warning of lost material is a fault in a saved recording; a discarded one has none to report.
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    dependencies.recorders[0].alive = False
    supervisor.check_health(elapsed_s=60)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    assert "notify.close:warning:audio-recorder-stopped" in events
    end_notice = final_notification(dependencies)
    assert (end_notice["summary"], end_notice["body"]) == ("Recording discarded", "Nothing was saved.")


def test_the_session_answers_discard_requests_until_its_stop_ends(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, _events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    [session_control] = dependencies.session_controls
    assert session_control.on_discard_request == supervisor.on_discard_request
    assert not session_control.is_closed
    supervisor.stop()
    assert session_control.is_closed


def cancel_the_start(supervisor, dependencies) -> None:
    request_a_stop_as_soon_as_the_recorder_starts(supervisor, dependencies)


def fail_the_start(supervisor, dependencies) -> None:
    make_recorder = dependencies.make_recorder

    def make_recorder_that_exits_at_once(plan, log_file):
        # Like an ffmpeg that cannot open its device: the start fails, after the status (and the control) exist.
        recorder = make_recorder(plan, log_file)
        recorder.survives_start = False
        return recorder

    dependencies.make_recorder = make_recorder_that_exits_at_once


@pytest.mark.parametrize("end_the_start", [cancel_the_start, fail_the_start])
def test_a_start_that_ends_early_stops_answering_discard_requests(
    paths, settings, laptop_graph, tmp_path, end_the_start
) -> None:
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path)
    end_the_start(supervisor, dependencies)
    assert supervisor.start_or_fail() is False
    [session_control] = dependencies.session_controls
    assert session_control.is_closed
    assert supervisor.on_discard_request("") == "too-late"


def test_a_question_asked_while_obs_starts_names_the_video(paths, settings, laptop_graph, tmp_path) -> None:
    # The video may begin before the answer comes; the question must not name less than a discard deletes.
    supervisor, _events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    run_while_obs_loads(dependencies, lambda: supervisor.on_menu_item(DISCARD_ITEM_ID))
    supervisor.start()
    question = dependencies.notifier.showing[DISCARD_QUESTION_KEY]
    assert "will be deleted: the audio and the screen video." in question["body"]


def test_a_discard_while_obs_loads_starts_no_video_and_deletes_the_audio(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    run_while_obs_loads(dependencies, lambda: discard_from_the_tray(supervisor, dependencies))
    supervisor.start()
    status = read_status(paths.status_file)
    assert status is not None
    folder = Path(status.folder)
    supervisor.stop()
    assert not any(event.startswith("obs.start:") for event in events)
    assert recording_notification_summaries(dependencies) == [
        "Starting the video…",
        "Discarding…",
        "Recording discarded",
    ]
    assert not folder.exists()


def assert_the_start_ended_as_a_clean_discard(paths, settings, events, dependencies) -> None:
    """Check that a start that failed after a confirmed discard ended as that discard, with nothing left anywhere."""
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.phase, status.folder, status.warnings) == (SessionPhase.CANCELLED, "", [])
    assert status.is_discard_requested
    summaries = recording_notification_summaries(dependencies)
    assert summaries[-1] == "Recording discarded" and "Recording did not start" not in summaries
    assert list(settings.recordings_dir.iterdir()) == []
    assert "obs.shutdown" in events and "tray.hide" in events
    assert dependencies.session_controls[0].is_closed


def test_an_unexpected_error_while_obs_loads_after_a_discard_ends_as_the_discard(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # The discard was confirmed while OBS loaded, then something unexpected ended the start. "Recording did not start"
    # would leave the audio on disk, unnamed: a failed session is not finished by the after-session step.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    answers: list[str] = []

    def discard_then_fail() -> None:
        answers.append(supervisor.on_discard_request(""))
        raise RuntimeError("the OBS unit vanished")

    run_while_obs_loads(dependencies, discard_then_fail)
    assert supervisor.start_or_fail() is False
    assert answers == ["discarding"]
    assert not any(event.startswith("obs.start:") for event in events)
    assert_the_start_ended_as_a_clean_discard(paths, settings, events, dependencies)


def obs_that_fails_once_asked_to_record_after_a_discard(supervisor, dependencies, answers: list[str]) -> None:
    """Make OBS begin its video and name it, serve a discard during its start, then fail with an unexpected error."""
    make_obs_backend = dependencies.make_obs_backend

    def make_obs_backend_that_fails_as_it_records(sleep):
        obs = make_obs_backend(sleep)

        def start_recording_then_fail(desktop_device: str, mic_device: str) -> None:
            obs.events.append(f"obs.start:{desktop_device}|{mic_device}")
            obs.recording_file.write_bytes(b"mp4")
            written_at = int(FIXED_NOW.timestamp())
            obs.state = ObsScriptState(True, 1, True, True, str(obs.recording_file), "", written_at)
            answers.append(supervisor.on_discard_request(""))  # served during one of its polls
            raise RuntimeError("the OBS unit vanished")

        obs.start_recording = start_recording_then_fail
        return obs

    dependencies.make_obs_backend = make_obs_backend_that_fails_as_it_records


def test_an_unexpected_error_after_obs_was_asked_to_record_ends_as_the_discard(
    paths, settings, laptop_graph, tmp_path
) -> None:
    # OBS was asked to record, so a video may be on disk: it is found as a given-up OBS's, and deleted once OBS exited.
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")
    answers: list[str] = []
    obs_that_fails_once_asked_to_record_after_a_discard(supervisor, dependencies, answers)
    assert supervisor.start_or_fail() is False
    assert answers == ["discarding"]
    assert not dependencies.backends[0].recording_file.exists()
    assert_the_start_ended_as_a_clean_discard(paths, settings, events, dependencies)


def test_a_failed_start_closes_the_question_and_ignores_a_late_discard(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, mode="video", obs_failure="OBS is already open — close it"
    )
    make_obs_backend_while_the_recorder_dies = obs_backend_factory_that_kills_the_recorder(dependencies)
    questions: list[dict] = []

    def ask_whether_to_discard_then_make_the_obs_backend(sleep):
        supervisor.on_menu_item(DISCARD_ITEM_ID)
        questions.append(dependencies.notifier.showing[DISCARD_QUESTION_KEY])
        return make_obs_backend_while_the_recorder_dies(sleep)

    dependencies.make_obs_backend = ask_whether_to_discard_then_make_the_obs_backend
    assert supervisor.start_or_fail() is False
    assert f"notify.close:{DISCARD_QUESTION_KEY}" in events
    questions[0]["on_action"]("discard")
    assert final_notification(dependencies)["summary"] == "Recording did not start"
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED and not status.is_discard_requested
    assert "request_stop" not in events


# --- the work marked due -------------------------------------------------------------------------------------------


def due_mark_events(events: list[str]) -> list[str]:
    """Return the events of the marks written, in order: ``due:transcript:<language>`` and ``due:listening-copy``."""
    return [event for event in events if event.startswith("due:")]


def job_launch_events(events: list[str]) -> list[str]:
    """Return the events of the jobs started, in order: ``listening-copy:…`` and ``transcribe:…``."""
    return [event for event in events if event.startswith(("listening-copy:", "transcribe:"))]


def test_a_save_marks_each_job_due_before_it_starts(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.stop()
    assert events.index("notify:recording:Saved 00:01") < events.index("due:listening-copy")
    assert events.index("due:listening-copy") < events.index("listening-copy:.mka:4242")
    assert events.index("due:transcript:en") < events.index("transcribe:.mka:en")
    recording_name = f"{folder.name}.mka"
    assert dependencies.due_marks == [
        (folder, DueKind.LISTENING_COPY, DueMark(recording_name, attempts=0)),
        (folder, DueKind.TRANSCRIPT, DueMark(recording_name, language="en", attempts=0)),
    ]


def test_the_shutdown_is_asked_once_after_the_marks_and_before_the_launches(
    paths, settings, laptop_graph, tmp_path
) -> None:
    supervisor, events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    supervisor.stop()
    asked_at = events.index("shutting-down?")
    assert events.count("shutting-down?") == 1
    assert all(events.index(event) < asked_at for event in due_mark_events(events))
    assert all(events.index(event) > asked_at for event in job_launch_events(events))


def test_a_transcript_of_the_video_is_marked_due_on_the_video(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path, mode="video")
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    assert due_mark_events(events) == ["due:transcript:en"]
    assert dependencies.due_marks == [(folder, DueKind.TRANSCRIPT, DueMark(f"{folder.name}.mp4", "en", 0))]
    assert job_launch_events(events) == ["listening-copy:none:4242", "transcribe:.mp4:en"]


@pytest.mark.parametrize("no_transcript_by", ["the request", "the stop", "a missing whisper.cpp"])
def test_no_transcript_is_marked_due_when_none_is_made(
    paths, settings, laptop_graph, tmp_path, no_transcript_by: str
) -> None:
    options = {
        "transcribe": no_transcript_by != "the request",
        "transcriber_ready": no_transcript_by != "a missing whisper.cpp",
    }
    supervisor, events, _dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path, **options)
    if no_transcript_by == "the stop":
        request_stop_without_transcription(paths)
    supervisor.stop()
    assert due_mark_events(events) == ["due:listening-copy"]
    assert job_launch_events(events) == ["listening-copy:.mka:4242"]


@pytest.mark.parametrize("stream_count", [1, 3])
def test_no_listening_copy_is_marked_due_without_two_tracks(
    paths, settings, laptop_graph, tmp_path, stream_count: int
) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    dependencies.probe_audio_stream_count = lambda _recording: stream_count
    supervisor.stop()
    assert due_mark_events(events) == ["due:transcript:en"]
    assert "listening-copy:none:4242" in events


def test_nothing_is_marked_due_or_started_when_nothing_was_saved(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    assert final_notification(dependencies)["summary"] == "Recording failed: no audio was saved"
    assert due_mark_events(events) == [] and job_launch_events(events) == []
    # Asked once, for the catch-up of missed work, which runs after a failed save too.
    assert events.count("shutting-down?") == 1


def test_a_discard_marks_nothing_due(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    assert due_mark_events(events) == [] and "shutting-down?" not in events


def test_a_start_that_failed_during_a_discard_marks_nothing_due(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")

    def discard_then_fail() -> None:
        supervisor.on_discard_request("")
        raise RuntimeError("the OBS unit vanished")

    run_while_obs_loads(dependencies, discard_then_fail)
    assert supervisor.start_or_fail() is False
    assert recording_notification_summaries(dependencies)[-1] == "Recording discarded"
    assert due_mark_events(events) == [] and "shutting-down?" not in events


@pytest.mark.parametrize("failure", [OSError(errno.EROFS, "Read-only file system"), ValueError("a bug in the mark")])
def test_a_mark_that_cannot_be_written_never_costs_a_launch(
    paths, settings, laptop_graph, tmp_path, caplog, failure: Exception
) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)

    def fail_to_mark(_folder: Path, _kind: DueKind, _mark: DueMark) -> None:
        raise failure

    dependencies.mark_work_due = fail_to_mark
    with caplog.at_level(logging.WARNING):
        supervisor.stop()
    assert job_launch_events(events) == ["listening-copy:.mka:4242", "transcribe:.mka:en"]
    shown_summaries = [shown["summary"] for shown in dependencies.notifier.shown]
    assert "Transcription did not start" not in shown_summaries and "No listening copy" not in shown_summaries
    assert "the transcript mark could not be written" in caplog.text
    assert "the listening-copy mark could not be written" in caplog.text
    assert events[-1] == "catch-up"


def test_while_shutting_down_the_work_is_marked_due_and_no_job_starts(
    paths, settings, laptop_graph, tmp_path, caplog
) -> None:
    # At a power-off the save runs while the system stops: a job started now is killed within seconds, and its
    # refusal could not be shown. The marks keep the work due for the next start.
    supervisor, events, dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, shutting_down=True
    )
    with caplog.at_level(logging.INFO):
        supervisor.stop()
    assert due_mark_events(events) == ["due:listening-copy", "due:transcript:en"]
    assert job_launch_events(events) == []
    shown_summaries = [shown["summary"] for shown in dependencies.notifier.shown]
    assert "Transcription did not start" not in shown_summaries and "No listening copy" not in shown_summaries
    final = final_notification(dependencies)
    assert final["summary"] == "Saved 00:01" and TRANSCRIPT_FOLLOWS_NOTE in final["body"].splitlines()
    assert "the user manager is stopping" in caplog.text
    assert events[-1] == "tray.hide"
    assert dependencies.session_controls[0].is_closed


def test_a_shutdown_check_that_fails_still_starts_the_jobs(paths, settings, laptop_graph, tmp_path, caplog) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def fail_to_check() -> bool:
        raise RuntimeError("a bug in the check")

    dependencies.is_shutting_down = fail_to_check
    with caplog.at_level(logging.ERROR):
        supervisor.stop()
    assert job_launch_events(events) == ["listening-copy:.mka:4242", "transcribe:.mka:en"]
    assert "cannot tell whether the system is shutting down" in caplog.text


# --- the catch-up of missed work -----------------------------------------------------------------------------------


def test_a_save_starts_the_catch_up_last_after_the_tray_is_hidden(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    session_control = dependencies.session_controls[0]
    closed_when_the_catch_up_started: list[bool] = []

    def start_catch_up() -> None:
        closed_when_the_catch_up_started.append(session_control.is_closed)
        events.append("catch-up")

    dependencies.start_catch_up = start_catch_up
    supervisor.stop()
    assert events[-2:] == ["tray.hide", "catch-up"]
    assert events.index("transcribe:.mka:en") < events.index("catch-up")
    assert closed_when_the_catch_up_started == [True]


def test_a_failed_save_starts_the_catch_up_too(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, folder = started_session(paths, settings, laptop_graph, tmp_path)
    (folder / f"{folder.name}.mka").unlink()
    supervisor.stop()
    assert final_notification(dependencies)["summary"] == "Recording failed: no audio was saved"
    assert events[-1] == "catch-up"


def test_a_save_without_a_transcript_starts_the_catch_up_too(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, _dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, transcribe=False
    )
    supervisor.stop()
    assert events.count("catch-up") == 1


def test_a_discard_starts_no_catch_up(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)
    discard_from_the_tray(supervisor, dependencies)
    supervisor.stop()
    assert "catch-up" not in events


def test_a_start_that_failed_during_a_discard_starts_no_catch_up(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, dependencies = make_supervisor(paths, settings, laptop_graph, tmp_path, mode="video")

    def discard_then_fail() -> None:
        supervisor.on_discard_request("")
        raise RuntimeError("the OBS unit vanished")

    run_while_obs_loads(dependencies, discard_then_fail)
    assert supervisor.start_or_fail() is False
    assert "catch-up" not in events


def test_a_start_that_failed_starts_no_catch_up(paths, settings, laptop_graph, tmp_path) -> None:
    supervisor, events, _dependencies = make_supervisor(
        paths, settings, laptop_graph, tmp_path, missing_tools=["ffmpeg"]
    )
    assert supervisor.start_or_fail() is False
    assert "catch-up" not in events


def test_while_shutting_down_no_catch_up_starts(paths, settings, laptop_graph, tmp_path, caplog) -> None:
    supervisor, events, _dependencies, _folder = started_session(
        paths, settings, laptop_graph, tmp_path, shutting_down=True
    )
    with caplog.at_level(logging.INFO):
        supervisor.stop()
    assert "catch-up" not in events
    assert events.count("shutting-down?") == 1
    assert "the catch-up of missed work waits for the next start" in caplog.text


@pytest.mark.parametrize("failure", [UnitError("could not start duotape-catch-up"), RuntimeError("a bug")])
def test_a_catch_up_that_cannot_start_is_logged_and_the_stop_ends_normally(
    paths, settings, laptop_graph, tmp_path, caplog, failure: Exception
) -> None:
    supervisor, events, dependencies, _folder = started_session(paths, settings, laptop_graph, tmp_path)

    def fail_to_start() -> None:
        raise failure

    dependencies.start_catch_up = fail_to_start
    with caplog.at_level(logging.WARNING):
        supervisor.stop()
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.SAVED
    assert events[-1] == "tray.hide" and dependencies.session_controls[0].is_closed
    assert "the catch-up of missed work did not start" in caplog.text
    shown_summaries = [shown["summary"] for shown in dependencies.notifier.shown]
    assert shown_summaries[-1] == "Saved 00:01"
