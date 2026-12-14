from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from duotape.after_session import run_after_session
from duotape.crash_recovery import CollectedVideo, CrashedVideo, LocatedVideo
from duotape.discard import CRASHED_DISCARD_NOTE
from duotape.obs_stop import (
    NO_VIDEO_FILE_FOUND_AFTER_A_CRASH,
    OBS_MAY_BE_RECORDING_PROBLEM,
    OBS_STILL_OPEN_PROBLEM,
)
from duotape.package_data import ICON_APP, ICON_IDLE, ICON_WARNING
from duotape.recording_folder import AUDIO_SUFFIX, RECORDER_LOG_NAME, recording_file
from duotape.runtime_paths import RuntimePaths
from duotape.session_state import SessionPhase, SessionStatus, read_status, write_status

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")

NOTIFY_EVENT_PREFIX = "notify "


class FakeCrashedVideo(CrashedVideo):
    """Stands in for OBS after a crash, and records what the after-session step asked of it.

    It subclasses ``CrashedVideo`` only to be accepted where one is; it never calls the real ``__init__``, so the real
    class's OBS wiring is never set up, and only the methods below run.
    """

    def __init__(
        self,
        events: list[str],
        collected: CollectedVideo | None,
        located: LocatedVideo | None = None,
        *,
        is_obs_gone_after_closing: bool = True,
    ) -> None:
        self.events = events
        self.is_obs_gone_after_closing = is_obs_gone_after_closing
        self.collected = collected or CollectedVideo()
        self.located = located or LocatedVideo()

    def stop_and_locate(self, status: SessionStatus) -> LocatedVideo:
        self.events.append(f"locate the {status.mode} session's video")
        return self.located

    def collect(self, status: SessionStatus) -> CollectedVideo:
        self.events.append(f"collect the {status.mode} session's video")
        return self.collected

    def close_obs(self) -> bool:
        self.events.append("close OBS")
        return self.is_obs_gone_after_closing


@pytest.fixture
def icons_shown() -> list[str]:
    """The icons of the notifications a test's runs showed, in order; the test passes it to ``run``."""
    return []


def run_with_events(
    paths: RuntimePaths,
    *,
    environment: dict[str, str] | None = None,
    collected: CollectedVideo | None = None,
    located: LocatedVideo | None = None,
    is_obs_gone_after_closing: bool = True,
    icons_shown: list[str] | None = None,
) -> tuple[list[str], list[str]]:
    """Run the after-session step; return what it did, in order, and the bodies of its notifications.

    Parameters
    ----------
    paths
        The runtime paths of the session that ended.
    environment
        The environment systemd gives the step (``SERVICE_RESULT``).
    collected
        What the stand-in for OBS collects of a crashed session's video.
    located
        Where the stand-in for OBS says the video is, for a discard.
    is_obs_gone_after_closing
        What closing OBS returns: whether no OBS is left in duotape's unit.
    icons_shown
        When given, each notification's icon is appended to it, in order.
    """
    events: list[str] = []
    bodies: list[str] = []

    def notify(summary: str, body: str, *_urgency: object, icon: str = ICON_APP, **_options: object) -> None:
        events.append(f"{NOTIFY_EVENT_PREFIX}{summary}")
        bodies.append(body)
        if icons_shown is not None:
            icons_shown.append(icon)

    crashed_video = FakeCrashedVideo(events, collected, located, is_obs_gone_after_closing=is_obs_gone_after_closing)
    run_after_session(paths, environment=environment or {}, notify=notify, crashed_video=crashed_video)
    return events, bodies


def run(
    paths: RuntimePaths, *, environment: dict[str, str] | None = None, icons_shown: list[str] | None = None
) -> list[str]:
    """Run the after-session step; return the summaries of the notifications it showed.

    Parameters
    ----------
    paths
        The runtime paths of the session that ended.
    environment
        The environment systemd gives the step (``SERVICE_RESULT``).
    icons_shown
        When given, each notification's icon is appended to it, in order.
    """
    events, _bodies = run_with_events(paths, environment=environment, icons_shown=icons_shown)
    return [event.removeprefix(NOTIFY_EVENT_PREFIX) for event in events if event.startswith(NOTIFY_EVENT_PREFIX)]


def test_after_session_reports_unclean_end(paths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", "2026-11-24T14:00", "/r/x"))
    notifications = run(paths)
    assert notifications == ["Recording stopped unexpectedly"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_a_crash_report_shows_the_warning_icon(paths, icons_shown: list[str]) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", "2026-11-24T14:00", "/r/x"))
    run(paths, icons_shown=icons_shown)
    assert icons_shown == [ICON_WARNING]


def test_after_session_reports_a_cancel_with_the_idle_icon(paths, icons_shown: list[str]) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", "2026-11-24T14:00", ""))
    run(paths, environment={"SERVICE_RESULT": "success"}, icons_shown=icons_shown)
    assert icons_shown == [ICON_IDLE]


def test_each_start_that_never_recorded_shows_its_icon(paths, icons_shown: list[str]) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", "2026-11-24T14:00", ""))
    run(paths, environment={"SERVICE_RESULT": "success"}, icons_shown=icons_shown)
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", "2026-11-24T14:00", ""))
    run(paths, environment={"SERVICE_RESULT": "exit-code"}, icons_shown=icons_shown)
    assert icons_shown == [ICON_IDLE, ICON_WARNING]


def test_after_session_quiet_after_clean_stop(paths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "audio", "2026-11-24T14:00", "/r/x"))
    assert run(paths) == []


def test_after_session_reports_a_session_that_never_got_a_folder(paths) -> None:
    # The unit died before the supervisor wrote anything (a missing library, a crash on import): only the "starting"
    # mark of the command line exists. That death used to be silent.
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", "2026-11-24T14:00", ""))
    notifications = run(paths)
    assert notifications == ["Recording did not start"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_after_session_calls_a_start_that_was_stopped_on_request_cancelled(paths) -> None:
    # A stop that lands while the supervisor is still being loaded ends the process before it can handle the signal,
    # so only the "starting" mark exists, as after a crash. systemd tells the two apart: a unit that ended by its
    # own stop signal has the result "success". Seen live on 2026-11-24, when it was reported as a failed start.
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", "2026-11-24T14:00", ""))
    notifications = run(paths, environment={"SERVICE_RESULT": "success"})
    assert notifications == ["Recording cancelled"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.CANCELLED


@pytest.mark.parametrize("service_result", ["exit-code", "signal", "core-dump", "timeout", "oom-kill"])
def test_after_session_reports_a_start_that_died_by_itself_as_failed(paths, service_result: str) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", "2026-11-24T14:00", ""))
    notifications = run(paths, environment={"SERVICE_RESULT": service_result})
    assert notifications == ["Recording did not start"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_after_session_keeps_calling_a_stopped_recording_that_was_not_saved_unexpected(
    paths,
) -> None:
    # Once a meeting folder exists there may be material in it, so a clean unit result changes nothing.
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", "2026-11-24T14:00", "/r/x"))
    notifications = run(paths, environment={"SERVICE_RESULT": "success"})
    assert notifications == ["Recording stopped unexpectedly"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_a_crashed_video_is_collected_before_the_report_and_obs_closed_after_it(paths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "video", "2026-11-30T16:28", "/r/x"))
    events, bodies = run_with_events(paths, collected=CollectedVideo())
    assert events == ["collect the video session's video", "notify Recording stopped unexpectedly", "close OBS"]
    assert bodies == ["duotape exited before saving cleanly. What was recorded is in /r/x."]


def test_the_end_state_is_saved_before_the_video_is_collected(paths) -> None:
    # Collecting touches the recordings' filesystem. On a network mount that stopped answering it can hang until
    # systemd kills this step, which must then cost only the notification, not leave the status at "recording".
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "video", "2026-11-30T16:28", "/r/x"))
    phases_while_collecting: list[SessionPhase] = []

    class CrashedVideoReadingTheStatus(FakeCrashedVideo):
        def collect(self, status: SessionStatus) -> CollectedVideo:
            saved_status = read_status(paths.status_file)
            assert saved_status is not None
            phases_while_collecting.append(saved_status.phase)
            return super().collect(status)

    crashed_video = CrashedVideoReadingTheStatus([], None)
    run_after_session(paths, environment={}, notify=lambda *_arguments, **_options: None, crashed_video=crashed_video)
    assert phases_while_collecting == [SessionPhase.FAILED]


def test_a_video_left_where_obs_wrote_it_is_named(paths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "video", "2026-11-30T16:28", "/r/x"))
    _events, bodies = run_with_events(paths, collected=CollectedVideo(left_file=Path("/r/obs.mp4")))
    assert bodies == [
        "duotape exited before saving cleanly. What was recorded is in /r/x. The screen video is still at /r/obs.mp4."
    ]


def test_a_leftover_obs_is_closed_after_any_unclean_end(paths) -> None:
    # Until OBS records, the status says audio: OBS can load for half a minute, and a crash then leaves it open.
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "audio", "2026-11-30T16:28", "/r/x"))
    events, _bodies = run_with_events(paths)
    assert events == ["collect the audio session's video", "notify Recording stopped unexpectedly", "close OBS"]


def test_a_start_that_died_before_it_had_a_folder_still_closes_obs(paths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", "2026-11-30T16:28", ""))
    events, _bodies = run_with_events(paths)
    assert events == ["collect the video session's video", "notify Recording did not start", "close OBS"]


def test_a_clean_end_leaves_obs_alone(paths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "video", "2026-11-30T16:28", "/r/x"))
    events, _bodies = run_with_events(paths)
    assert events == []


@pytest.fixture
def discarded_meeting(tmp_path: Path, paths: RuntimePaths) -> Path:
    """A meeting folder with the recorder's audio and log, a file of the user's own, and the level files."""
    folder = tmp_path / "recordings" / "2026-11-30_1628_crash"
    folder.mkdir(parents=True)
    recording_file(folder, AUDIO_SUFFIX).write_bytes(b"audio")
    (folder / RECORDER_LOG_NAME).write_text("log", encoding="utf-8")
    for track in ("them", "me"):
        paths.levels_file(track).write_text("levels", encoding="utf-8")
    return folder


def write_discard_status(
    paths: RuntimePaths,
    folder: Path,
    phase: SessionPhase,
    mode: str = "audio",
    *,
    is_obs_asked_to_record: bool = False,
) -> None:
    status = SessionStatus(
        phase,
        mode,
        "2026-11-30T16:28:00",
        str(folder),
        is_discard_requested=True,
        is_obs_asked_to_record=is_obs_asked_to_record,
    )
    write_status(paths.status_file, status)


def test_a_crashed_discard_is_finished_not_saved(paths, discarded_meeting, icons_shown: list[str]) -> None:
    write_discard_status(paths, discarded_meeting, SessionPhase.STOPPING)
    events, bodies = run_with_events(paths, icons_shown=icons_shown)
    assert events == ["locate the audio session's video", "close OBS", "notify Recording discarded"]
    assert bodies == ["Nothing was saved."]
    assert icons_shown == [ICON_IDLE]
    assert not discarded_meeting.exists()
    assert not paths.levels_file("them").exists() and not paths.levels_file("me").exists()
    status = read_status(paths.status_file)
    assert status is not None
    assert (status.phase, status.folder, status.warnings) == (SessionPhase.CANCELLED, "", [])
    assert status.is_discard_requested


def test_a_crash_before_the_stop_began_is_still_a_discard(paths, discarded_meeting) -> None:
    # The flag is written only after the user confirmed, so a phase still "recording" is a discard to finish.
    write_discard_status(paths, discarded_meeting, SessionPhase.RECORDING)
    events, bodies = run_with_events(paths)
    assert "notify Recording discarded" in events
    assert bodies == ["Nothing was saved."]
    assert not discarded_meeting.exists()


def test_a_crashed_discard_deletes_the_confirmed_video_where_obs_wrote_it(paths, discarded_meeting) -> None:
    obs_video = discarded_meeting.parent / "obs.mp4"
    obs_video.write_bytes(b"video")
    write_discard_status(paths, discarded_meeting, SessionPhase.STOPPING, mode="video")
    located = LocatedVideo(file=obs_video, is_stop_confirmed=True)
    events, bodies = run_with_events(paths, located=located)
    assert events == ["locate the video session's video", "close OBS", "notify Recording discarded"]
    assert bodies == ["Nothing was saved."]
    assert not obs_video.exists() and not discarded_meeting.exists()


def test_a_crashed_discard_whose_stop_obs_did_not_confirm_names_the_video_and_deletes_nothing_of_it(
    paths, discarded_meeting, icons_shown: list[str]
) -> None:
    obs_video = discarded_meeting.parent / "obs.mp4"
    obs_video.write_bytes(b"video")
    write_discard_status(paths, discarded_meeting, SessionPhase.STOPPING, mode="video")
    located = LocatedVideo(file=obs_video, is_stop_confirmed=False)
    events, bodies = run_with_events(paths, located=located, is_obs_gone_after_closing=False, icons_shown=icons_shown)
    assert events == ["locate the video session's video", "close OBS", "notify Discarded, with problems"]
    assert bodies == [f"{CRASHED_DISCARD_NOTE}\nOBS may still be recording. Close it, then delete {obs_video}."]
    assert icons_shown == [ICON_WARNING]
    assert obs_video.read_bytes() == b"video"
    assert not discarded_meeting.exists()


def test_a_crashed_discard_that_leaves_files_says_so(paths, discarded_meeting) -> None:
    own_file = discarded_meeting / "notes.txt"
    own_file.write_text("mine", encoding="utf-8")
    write_discard_status(paths, discarded_meeting, SessionPhase.STOPPING)
    events, bodies = run_with_events(paths)
    assert events[-1] == "notify Discarded, with problems"
    assert bodies == [f"{CRASHED_DISCARD_NOTE}\nYour other files in {discarded_meeting} were kept."]
    assert own_file.read_text(encoding="utf-8") == "mine"
    status = read_status(paths.status_file)
    assert status is not None
    assert status.phase is SessionPhase.CANCELLED and status.folder == str(discarded_meeting)
    assert status.warnings == [CRASHED_DISCARD_NOTE, f"Your other files in {discarded_meeting} were kept."]


def test_a_crashed_discard_is_saved_as_cancelled_before_the_files_are_touched(paths, discarded_meeting) -> None:
    write_discard_status(paths, discarded_meeting, SessionPhase.STOPPING)
    phases_while_locating: list[SessionPhase] = []

    class CrashedVideoReadingTheStatus(FakeCrashedVideo):
        def stop_and_locate(self, status: SessionStatus) -> LocatedVideo:
            saved_status = read_status(paths.status_file)
            assert saved_status is not None
            phases_while_locating.append(saved_status.phase)
            return super().stop_and_locate(status)

    crashed_video = CrashedVideoReadingTheStatus([], None)
    run_after_session(paths, environment={}, notify=lambda *_arguments, **_options: None, crashed_video=crashed_video)
    assert phases_while_locating == [SessionPhase.CANCELLED]


@pytest.mark.parametrize(
    ("is_obs_gone_after_closing", "expected_body"),
    [
        (True, f"{CRASHED_DISCARD_NOTE}\n{NO_VIDEO_FILE_FOUND_AFTER_A_CRASH}"),
        (False, f"{CRASHED_DISCARD_NOTE}\n{OBS_MAY_BE_RECORDING_PROBLEM}\n{NO_VIDEO_FILE_FOUND_AFTER_A_CRASH}"),
    ],
    ids=["obs-gone", "obs-left"],
)
def test_a_crashed_audio_discard_whose_obs_was_asked_to_record_is_never_clean(
    paths, discarded_meeting, is_obs_gone_after_closing: bool, expected_body: str
) -> None:
    # The start gave OBS up, so the status says audio, but OBS may have begun late: a video of this recording may be
    # on disk, where only OBS's report, which a crash cannot trust, would say. The end says where to look.
    write_discard_status(paths, discarded_meeting, SessionPhase.STOPPING, is_obs_asked_to_record=True)
    events, bodies = run_with_events(paths, is_obs_gone_after_closing=is_obs_gone_after_closing)
    assert events == ["locate the audio session's video", "close OBS", "notify Discarded, with problems"]
    assert bodies == [expected_body]
    assert not discarded_meeting.exists()


@pytest.mark.parametrize(
    ("is_obs_gone_after_closing", "expected_summary", "expected_body"),
    [
        (True, "Recording discarded", "Nothing was saved."),
        (False, "Discarded, with problems", f"{CRASHED_DISCARD_NOTE}\n{OBS_STILL_OPEN_PROBLEM}"),
    ],
    ids=["obs-closes", "obs-stays-open"],
)
def test_a_crashed_audio_discard_whose_obs_was_never_asked_to_record_names_only_an_obs_left_open(
    paths, discarded_meeting, is_obs_gone_after_closing: bool, expected_summary: str, expected_body: str
) -> None:
    # An OBS in duotape's unit that was never asked to record holds nothing of this recording, but one that does not
    # close keeps the microphone in use.
    write_discard_status(paths, discarded_meeting, SessionPhase.STOPPING)
    events, bodies = run_with_events(paths, is_obs_gone_after_closing=is_obs_gone_after_closing)
    assert events == ["locate the audio session's video", "close OBS", f"notify {expected_summary}"]
    assert bodies == [expected_body]


def test_a_crash_without_the_discard_flag_is_still_reported_as_unexpected(paths, discarded_meeting) -> None:
    write_status(
        paths.status_file, SessionStatus(SessionPhase.STOPPING, "audio", "2026-11-30T16:28:00", str(discarded_meeting))
    )
    assert run(paths) == ["Recording stopped unexpectedly"]
    assert recording_file(discarded_meeting, AUDIO_SUFFIX).exists()


DISCARD_STARTED_AT = "2026-11-30T16:28:00"
SECONDS_INTO_THE_DISCARDED_SESSION = 30
AN_HOUR_S = 3600
STALE_REPORT_AGE_S = 60
LAST_HANDLED_SEQUENCE = 3
STOP_TIMEOUT_S = 15


def real_crashed_video(
    paths: RuntimePaths,
    *,
    last_recording: str,
    is_recording: bool,
    is_started_by_duotape: bool = True,
    report_age_s: float = 0.0,
    is_obs_gone_after_closing: bool = True,
    has_report: bool = True,
) -> CrashedVideo:
    """Return a real ``CrashedVideo`` over an OBS report; OBS never answers a stop command."""
    crashed_at_s = datetime.fromisoformat(DISCARD_STARTED_AT).timestamp() + SECONDS_INTO_THE_DISCARDED_SESSION
    if has_report:
        report = {
            "loaded": True,
            "seq_handled": LAST_HANDLED_SEQUENCE,
            "recording": is_recording,
            "started_by_duotape": is_started_by_duotape,
            "last_recording": last_recording,
            "error": "",
            "written_at": int(crashed_at_s - report_age_s),
        }
        paths.obs_state_file.write_text(json.dumps(report), encoding="utf-8")
    elapsed_s = [0.0]

    def sleep(seconds: float) -> None:
        elapsed_s[0] += seconds

    return CrashedVideo(
        paths,
        close_obs=lambda: is_obs_gone_after_closing,
        clock=lambda: elapsed_s[0],
        sleep=sleep,
        wall_clock=lambda: crashed_at_s + elapsed_s[0],
        stop_timeout_s=STOP_TIMEOUT_S,
    )


def discard_with_real_video(
    paths: RuntimePaths,
    folder: Path,
    crashed_video: CrashedVideo,
    *,
    mode: str = "video",
    is_obs_asked_to_record: bool = False,
) -> tuple[str, str]:
    """Run the after-session step on a crashed discard (of a video recording, by default); return the notice."""
    write_discard_status(paths, folder, SessionPhase.STOPPING, mode=mode, is_obs_asked_to_record=is_obs_asked_to_record)
    notices: list[tuple[str, str]] = []

    def notify(summary: str, body: str, *_urgency: object, **_options: object) -> None:
        notices.append((summary, body))

    run_after_session(paths, environment={}, notify=notify, crashed_video=crashed_video)
    assert len(notices) == 1
    return notices[0]


def an_obs_video(folder: Path, *, seconds_from_start: float) -> Path:
    obs_video = folder.parent / "obs.mp4"
    obs_video.write_bytes(b"video")
    written_at_s = datetime.fromisoformat(DISCARD_STARTED_AT).timestamp() + seconds_from_start
    os.utime(obs_video, (written_at_s, written_at_s))
    return obs_video


def test_an_unconfirmed_stop_that_names_no_file_is_never_called_clean(paths, discarded_meeting) -> None:
    # OBS never answers the stop and its report names no file: OBS may still be recording.
    crashed_video = real_crashed_video(paths, last_recording="", is_recording=True, is_obs_gone_after_closing=False)
    summary, body = discard_with_real_video(paths, discarded_meeting, crashed_video)
    assert summary == "Discarded, with problems"
    assert body == f"{CRASHED_DISCARD_NOTE}\n{OBS_MAY_BE_RECORDING_PROBLEM}\n{NO_VIDEO_FILE_FOUND_AFTER_A_CRASH}"
    assert not discarded_meeting.exists()


def test_an_unconfirmed_stop_that_names_an_older_file_is_never_called_clean(paths, discarded_meeting) -> None:
    older_video = an_obs_video(discarded_meeting, seconds_from_start=-AN_HOUR_S)
    crashed_video = real_crashed_video(
        paths, last_recording=str(older_video), is_recording=True, is_obs_gone_after_closing=False
    )
    summary, body = discard_with_real_video(paths, discarded_meeting, crashed_video)
    assert summary == "Discarded, with problems"
    assert body == f"{CRASHED_DISCARD_NOTE}\n{OBS_MAY_BE_RECORDING_PROBLEM}\n{NO_VIDEO_FILE_FOUND_AFTER_A_CRASH}"
    assert older_video.exists()


@pytest.mark.parametrize("case", ["no report", "started by hand", "stopped, names no file", "stopped, older file"])
def test_a_video_discard_that_found_no_video_says_so(paths, discarded_meeting, case: str) -> None:
    older_video = an_obs_video(discarded_meeting, seconds_from_start=-AN_HOUR_S)
    crashed_video = {
        "no report": lambda: real_crashed_video(paths, last_recording="", is_recording=False, has_report=False),
        "started by hand": lambda: real_crashed_video(
            paths, last_recording=str(older_video), is_recording=True, is_started_by_duotape=False
        ),
        "stopped, names no file": lambda: real_crashed_video(paths, last_recording="", is_recording=False),
        "stopped, older file": lambda: real_crashed_video(paths, last_recording=str(older_video), is_recording=False),
    }[case]()
    summary, body = discard_with_real_video(paths, discarded_meeting, crashed_video)
    assert summary == "Discarded, with problems"
    assert body == f"{CRASHED_DISCARD_NOTE}\n{NO_VIDEO_FILE_FOUND_AFTER_A_CRASH}"
    assert older_video.exists()


def test_a_stale_stopped_report_with_obs_gone_after_closing_is_confirmed(paths, discarded_meeting) -> None:
    obs_video = an_obs_video(discarded_meeting, seconds_from_start=SECONDS_INTO_THE_DISCARDED_SESSION)
    crashed_video = real_crashed_video(
        paths, last_recording=str(obs_video), is_recording=False, report_age_s=STALE_REPORT_AGE_S
    )
    summary, body = discard_with_real_video(paths, discarded_meeting, crashed_video)
    assert (summary, body) == ("Recording discarded", "Nothing was saved.")
    assert not obs_video.exists()


def test_a_stale_stopped_report_with_obs_left_after_closing_confirms_nothing(paths, discarded_meeting) -> None:
    obs_video = an_obs_video(discarded_meeting, seconds_from_start=SECONDS_INTO_THE_DISCARDED_SESSION)
    crashed_video = real_crashed_video(
        paths,
        last_recording=str(obs_video),
        is_recording=False,
        report_age_s=STALE_REPORT_AGE_S,
        is_obs_gone_after_closing=False,
    )
    summary, body = discard_with_real_video(paths, discarded_meeting, crashed_video)
    assert summary == "Discarded, with problems"
    assert body == f"{CRASHED_DISCARD_NOTE}\nOBS may still be recording. Close it, then delete {obs_video}."
    assert obs_video.exists()


def test_a_fresh_stopped_report_deletes_the_video_but_says_obs_is_still_open(paths, discarded_meeting) -> None:
    obs_video = an_obs_video(discarded_meeting, seconds_from_start=SECONDS_INTO_THE_DISCARDED_SESSION)
    crashed_video = real_crashed_video(
        paths, last_recording=str(obs_video), is_recording=False, is_obs_gone_after_closing=False
    )
    assert discard_with_real_video(paths, discarded_meeting, crashed_video) == (
        "Discarded, with problems",
        f"{CRASHED_DISCARD_NOTE}\n{OBS_STILL_OPEN_PROBLEM}",
    )
    assert not obs_video.exists()


def test_obs_sentences_come_before_the_deletions_items(paths, discarded_meeting) -> None:
    kept_file = discarded_meeting / "notes.txt"
    kept_file.write_text("mine", encoding="utf-8")
    crashed_video = real_crashed_video(paths, last_recording="", is_recording=True, is_obs_gone_after_closing=False)
    _summary, body = discard_with_real_video(paths, discarded_meeting, crashed_video)
    assert body.split("\n") == [
        CRASHED_DISCARD_NOTE,
        OBS_MAY_BE_RECORDING_PROBLEM,
        NO_VIDEO_FILE_FOUND_AFTER_A_CRASH,
        f"Your other files in {discarded_meeting} were kept.",
    ]


def test_a_recording_started_by_hand_is_not_said_to_be_a_stuck_obs(paths, discarded_meeting) -> None:
    # OBS records something else, so closing it is refused; that is not this discard's OBS left open.
    crashed_video = real_crashed_video(
        paths, last_recording="", is_recording=True, is_started_by_duotape=False, is_obs_gone_after_closing=False
    )
    _summary, body = discard_with_real_video(paths, discarded_meeting, crashed_video)
    assert body == f"{CRASHED_DISCARD_NOTE}\n{NO_VIDEO_FILE_FOUND_AFTER_A_CRASH}"


# How a crashed audio discard ends when OBS holds nothing of it that can be named: clean when OBS was never asked to
# record, and otherwise saying where to look, since OBS may have begun late.
AUDIO_DISCARD_NOTICES_BY_OBS_ASKED = pytest.mark.parametrize(
    ("is_obs_asked_to_record", "expected_notice"),
    [
        (True, ("Discarded, with problems", f"{CRASHED_DISCARD_NOTE}\n{NO_VIDEO_FILE_FOUND_AFTER_A_CRASH}")),
        (False, ("Recording discarded", "Nothing was saved.")),
    ],
    ids=["asked-to-record", "never-asked"],
)


@AUDIO_DISCARD_NOTICES_BY_OBS_ASKED
def test_a_crashed_audio_discard_never_deletes_or_names_the_video_obs_reports(
    paths, discarded_meeting, is_obs_asked_to_record: bool, expected_notice: tuple[str, str]
) -> None:
    # In an audio session OBS's report may be from an OBS the user opened by hand on duotape's scene collection, and
    # the crash lost the report read as the start closed the given-up OBS: the video it names now, even one written
    # during the session, is never taken for this recording's.
    reported_video = an_obs_video(discarded_meeting, seconds_from_start=SECONDS_INTO_THE_DISCARDED_SESSION)
    crashed_video = real_crashed_video(paths, last_recording=str(reported_video), is_recording=False)
    notice = discard_with_real_video(
        paths, discarded_meeting, crashed_video, mode="audio", is_obs_asked_to_record=is_obs_asked_to_record
    )
    assert notice == expected_notice
    assert reported_video.read_bytes() == b"video"
    assert not paths.obs_command_file.exists()  # nothing is asked of that OBS


@AUDIO_DISCARD_NOTICES_BY_OBS_ASKED
def test_an_obs_recording_by_hand_is_never_named_by_a_crashed_audio_discard(
    paths, discarded_meeting, is_obs_asked_to_record: bool, expected_notice: tuple[str, str]
) -> None:
    # Closing an OBS that records is refused, and a recording someone else started is not this session's: that OBS is
    # said neither to be recording nor to be left open.
    crashed_video = real_crashed_video(
        paths, last_recording="", is_recording=True, is_started_by_duotape=False, is_obs_gone_after_closing=False
    )
    notice = discard_with_real_video(
        paths, discarded_meeting, crashed_video, mode="audio", is_obs_asked_to_record=is_obs_asked_to_record
    )
    assert notice == expected_notice
