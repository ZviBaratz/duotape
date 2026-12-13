from __future__ import annotations

import errno
import json
import os
from datetime import datetime
from pathlib import Path

import pytest

from duotape.crash_recovery import CollectedVideo, CrashedVideo, LocatedVideo
from duotape.runtime_paths import RuntimePaths
from duotape.session_state import SessionPhase, SessionStatus

SESSION_STARTED_AT = "2026-11-30T16:28:50"
MEETING_NAME = "2026-11-30_1628_crash"
OBS_FILE_NAME = "2026-11-30_16-28-52_duotape-obs.mp4"
VIDEO_BYTES = b"an MP4 OBS finished"
LAST_HANDLED_SEQUENCE = 3
STOP_TIMEOUT_S = 15
SECONDS_INTO_THE_SESSION = 30
AN_HOUR_S = 3600
# Older than the clean path's limit (10 s): OBS has stopped writing its report, so it is gone.
STALE_REPORT_AGE_S = 60


class FakeObsScript:
    """Plays OBS's control script after the supervisor died: every sleep, it answers a new command in state.json."""

    def __init__(
        self,
        paths: RuntimePaths,
        video_file: Path,
        *,
        recording: bool = True,
        answers: bool = True,
        started_by_duotape: bool = True,
        report_age_s: float = 0.0,
    ) -> None:
        self.paths = paths
        self.video_file = video_file
        self.recording = recording
        self.answers = answers
        self.started_by_duotape = started_by_duotape
        self.seq_handled = LAST_HANDLED_SEQUENCE
        self.now_s = 0.0
        self.crashed_at_s = seconds_since_epoch(SESSION_STARTED_AT, SECONDS_INTO_THE_SESSION)
        self.write_state(report_age_s)

    def clock(self) -> float:
        return self.now_s

    def wall_clock(self) -> float:
        return self.crashed_at_s + self.now_s

    def sleep(self, seconds: float) -> None:
        self.now_s += seconds
        command_file = self.paths.obs_command_file
        if not self.answers or not command_file.exists():
            return
        command = json.loads(command_file.read_text(encoding="utf-8"))
        # The script ignores a command numbered at or below the last one it handled.
        if command["seq"] <= self.seq_handled:
            return
        self.seq_handled = command["seq"]
        if command["action"] == "stop":
            # As the script does on OBS's "recording stopped" event.
            self.recording = False
            self.started_by_duotape = False
        self.write_state()

    def write_state(self, report_age_s: float = 0.0) -> None:
        state = {
            "loaded": True,
            "seq_handled": self.seq_handled,
            "recording": self.recording,
            "started_by_duotape": self.started_by_duotape,
            "last_recording": str(self.video_file),
            "error": "",
            "written_at": int(self.wall_clock() - report_age_s),
        }
        self.paths.obs_state_file.write_text(json.dumps(state), encoding="utf-8")


def seconds_since_epoch(local_time: str, offset_s: float) -> float:
    return datetime.fromisoformat(local_time).timestamp() + offset_s


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    runtime_paths = RuntimePaths(tmp_path / "runtime")
    runtime_paths.obs_dir.mkdir(parents=True)
    return runtime_paths


@pytest.fixture
def meeting_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "recordings" / MEETING_NAME
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def video_file(meeting_folder: Path) -> Path:
    """OBS's file in the recordings root, last written during the session."""
    obs_file = meeting_folder.parent / OBS_FILE_NAME
    obs_file.write_bytes(VIDEO_BYTES)
    written_at_s = seconds_since_epoch(SESSION_STARTED_AT, SECONDS_INTO_THE_SESSION)
    os.utime(obs_file, (written_at_s, written_at_s))
    return obs_file


def crashed_status(folder: Path, mode: str = "video") -> SessionStatus:
    return SessionStatus(SessionPhase.RECORDING, mode, SESSION_STARTED_AT, str(folder))


def recovery_for(paths: RuntimePaths, obs: FakeObsScript, close_obs=lambda: True) -> CrashedVideo:
    return CrashedVideo(
        paths,
        close_obs=close_obs,
        clock=obs.clock,
        sleep=obs.sleep,
        wall_clock=obs.wall_clock,
        stop_timeout_s=STOP_TIMEOUT_S,
    )


def test_a_crashed_video_is_stopped_and_moved_into_the_meeting_folder(paths, meeting_folder, video_file) -> None:
    obs = FakeObsScript(paths, video_file)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    meeting_video = meeting_folder / f"{MEETING_NAME}.mp4"
    assert collected == CollectedVideo()
    assert meeting_video.read_bytes() == VIDEO_BYTES
    assert not video_file.exists()
    # Numbered after the last command OBS handled, or the script would ignore it.
    assert json.loads(paths.obs_command_file.read_text(encoding="utf-8")) == {
        "seq": LAST_HANDLED_SEQUENCE + 1,
        "action": "stop",
    }
    assert not obs.recording


def test_a_video_obs_does_not_stop_is_named_where_it_is(paths, meeting_folder, video_file) -> None:
    # OBS may still be writing it, so it is not moved.
    obs = FakeObsScript(paths, video_file, answers=False)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    assert collected == CollectedVideo(left_file=video_file)
    assert video_file.read_bytes() == VIDEO_BYTES
    assert obs.now_s >= STOP_TIMEOUT_S


def test_a_recording_the_heartbeat_already_stopped_is_still_collected(paths, meeting_folder, video_file) -> None:
    # The script clears started_by_duotape when the recording stops, so a stopped recording never carries it.
    obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    assert collected == CollectedVideo()
    assert (meeting_folder / f"{MEETING_NAME}.mp4").read_bytes() == VIDEO_BYTES
    assert not paths.obs_command_file.exists()


def test_a_video_from_before_the_session_is_not_collected(paths, meeting_folder, video_file) -> None:
    # An earlier session's video, left where OBS wrote it, must not be filed under this meeting.
    written_before_s = seconds_since_epoch(SESSION_STARTED_AT, -AN_HOUR_S)
    os.utime(video_file, (written_before_s, written_before_s))
    obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    assert collected == CollectedVideo()
    assert video_file.exists()


def test_a_recording_duotape_did_not_start_is_left_alone(paths, meeting_folder, video_file) -> None:
    obs = FakeObsScript(paths, video_file, started_by_duotape=False)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    assert collected == CollectedVideo()
    assert not paths.obs_command_file.exists()
    assert obs.recording and video_file.exists()


def test_an_audio_only_session_has_no_video_to_collect(paths, meeting_folder, video_file) -> None:
    # The report can come from an OBS someone opened by hand on duotape's scene collection, whose script writes it
    # too; its recording, even one stopped during the session, is not this meeting's.
    obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder, mode="audio"))
    assert collected == CollectedVideo()
    assert not paths.obs_command_file.exists()
    assert video_file.exists()


def test_an_obs_that_is_gone_is_not_waited_for(paths, meeting_folder, video_file) -> None:
    # OBS died too: its report says recording but is no longer refreshed, so its file is only named.
    obs = FakeObsScript(paths, video_file, answers=False, report_age_s=STALE_REPORT_AGE_S)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    assert collected == CollectedVideo(left_file=video_file)
    assert not paths.obs_command_file.exists()
    assert obs.now_s == 0


def test_a_session_without_a_meeting_folder_sends_no_command(paths, meeting_folder, video_file) -> None:
    # A start that died before it made its folder has nowhere to put a video.
    obs = FakeObsScript(paths, video_file)
    status = SessionStatus(SessionPhase.STARTING, "video", SESSION_STARTED_AT, "")
    assert recovery_for(paths, obs).collect(status) == CollectedVideo()
    assert not paths.obs_command_file.exists()


def test_no_obs_state_means_no_video(paths, meeting_folder) -> None:
    recovery = CrashedVideo(paths, close_obs=lambda: True, clock=lambda: 0.0, sleep=lambda _seconds: None)
    assert recovery.collect(crashed_status(meeting_folder)) == CollectedVideo()


def test_a_video_on_another_filesystem_is_named_where_it_is(paths, meeting_folder, video_file, monkeypatch) -> None:
    # Across filesystems, or across two mount points of one, a move is a copy, which for a long meeting can outlast
    # the unit's stop timeout and take the crash report down with it. Only a rename is tried.
    def rename_across_mount_points(_source, _target) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    monkeypatch.setattr(os, "rename", rename_across_mount_points)
    obs = FakeObsScript(paths, video_file)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    assert collected == CollectedVideo(left_file=video_file)
    assert video_file.read_bytes() == VIDEO_BYTES
    assert list(meeting_folder.iterdir()) == []


def test_an_unconfirmed_stop_does_not_name_a_file_from_before_the_session(paths, meeting_folder, video_file) -> None:
    written_before_s = seconds_since_epoch(SESSION_STARTED_AT, -AN_HOUR_S)
    os.utime(video_file, (written_before_s, written_before_s))
    obs = FakeObsScript(paths, video_file, answers=False)
    assert recovery_for(paths, obs).collect(crashed_status(meeting_folder)) == CollectedVideo()


def test_a_video_that_cannot_be_moved_is_named_where_it_is(paths, meeting_folder, video_file) -> None:
    meeting_folder.rmdir()
    obs = FakeObsScript(paths, video_file)
    collected = recovery_for(paths, obs).collect(crashed_status(meeting_folder))
    assert collected == CollectedVideo(left_file=video_file)
    assert video_file.exists()


def test_closing_obs_reports_whether_none_is_left(paths, video_file) -> None:
    closes: list[str] = []

    def close_obs() -> bool:
        closes.append("closed")
        return False

    obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    assert recovery_for(paths, obs, close_obs=close_obs).close_obs() is False
    assert closes == ["closed"]


def test_an_obs_that_still_records_is_not_closed(paths, video_file) -> None:
    # Asked to close while recording, OBS would ask whether to stop. The heartbeat stops the recording within 15 s,
    # and the next start closes that OBS.
    closes: list[str] = []
    obs = FakeObsScript(paths, video_file)
    recovery = recovery_for(paths, obs, close_obs=lambda: closes.append("closed") is None)
    assert recovery.close_obs() is False
    assert closes == []


def test_locating_a_crashed_video_never_moves_it(paths, meeting_folder, video_file) -> None:
    obs = FakeObsScript(paths, video_file)
    located = recovery_for(paths, obs).stop_and_locate(crashed_status(meeting_folder))
    assert located == LocatedVideo(file=video_file, is_stop_confirmed=True)
    assert video_file.read_bytes() == VIDEO_BYTES
    assert list(meeting_folder.iterdir()) == []
    assert not obs.recording


def test_locating_a_video_whose_stop_obs_did_not_confirm_says_so(paths, meeting_folder, video_file) -> None:
    obs = FakeObsScript(paths, video_file, answers=False)
    located = recovery_for(paths, obs).stop_and_locate(crashed_status(meeting_folder))
    assert located == LocatedVideo(file=video_file, is_stop_confirmed=False, is_recording_reported=True)


def test_locating_a_video_from_an_obs_that_is_gone_says_the_stop_is_unconfirmed(
    paths, meeting_folder, video_file
) -> None:
    obs = FakeObsScript(paths, video_file, answers=False, report_age_s=STALE_REPORT_AGE_S)
    located = recovery_for(paths, obs).stop_and_locate(crashed_status(meeting_folder))
    assert located == LocatedVideo(file=video_file, is_stop_confirmed=False, is_recording_reported=True)


def test_locating_never_names_a_recording_started_by_hand_or_a_file_from_before_the_session(
    paths, meeting_folder, video_file
) -> None:
    by_hand = FakeObsScript(paths, video_file, started_by_duotape=False)
    # Not this session's recording: nothing of this session's is running, and no file is named as its.
    assert recovery_for(paths, by_hand).stop_and_locate(crashed_status(meeting_folder)) == LocatedVideo(
        is_stop_confirmed=True, is_recording_started_by_hand=True
    )
    assert not paths.obs_command_file.exists()
    written_before_s = seconds_since_epoch(SESSION_STARTED_AT, -AN_HOUR_S)
    os.utime(video_file, (written_before_s, written_before_s))
    stale = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    assert recovery_for(paths, stale).stop_and_locate(crashed_status(meeting_folder)) == LocatedVideo(
        is_stop_confirmed=True
    )


def test_a_stale_report_confirms_nothing(paths, meeting_folder, video_file) -> None:
    obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False, report_age_s=STALE_REPORT_AGE_S)
    located = recovery_for(paths, obs).stop_and_locate(crashed_status(meeting_folder))
    assert located == LocatedVideo(file=video_file, is_stop_confirmed=False, is_recording_reported=False)


def test_an_unconfirmed_stop_without_a_file_is_not_called_confirmed(paths, meeting_folder, video_file) -> None:
    written_before_s = seconds_since_epoch(SESSION_STARTED_AT, -AN_HOUR_S)
    os.utime(video_file, (written_before_s, written_before_s))
    obs = FakeObsScript(paths, video_file, answers=False)
    located = recovery_for(paths, obs).stop_and_locate(crashed_status(meeting_folder))
    assert located == LocatedVideo(is_stop_confirmed=False, is_recording_reported=True)


def test_locating_in_an_audio_session_tells_only_of_a_recording_started_by_hand(
    paths, meeting_folder, video_file
) -> None:
    # The report may be from an OBS the user opened by hand, so in an audio session it never names a file and nothing
    # is stopped. It tells only that someone else's recording runs, which is not this session's to report.
    by_hand = FakeObsScript(paths, video_file, started_by_duotape=False)
    assert recovery_for(paths, by_hand).stop_and_locate(crashed_status(meeting_folder, mode="audio")) == LocatedVideo(
        is_stop_confirmed=True, is_recording_started_by_hand=True
    )
    for report in (
        FakeObsScript(paths, video_file),  # a late recording the start had asked for: a crash cannot tell
        FakeObsScript(paths, video_file, recording=False, started_by_duotape=False),
        # A recording by hand in an OBS that no longer writes its report: that OBS is gone.
        FakeObsScript(paths, video_file, started_by_duotape=False, report_age_s=STALE_REPORT_AGE_S),
    ):
        located = recovery_for(paths, report).stop_and_locate(crashed_status(meeting_folder, mode="audio"))
        assert located == LocatedVideo()
    assert not paths.obs_command_file.exists()
    assert video_file.read_bytes() == VIDEO_BYTES


# The short clip of an OBS that began recording after the start gave it up: its status says audio.
LATE_CLIP_NAME = "2026-11-30_16-29-05_duotape-obs.mp4"
LATE_CLIP_BYTES = b"the seconds OBS recorded late"


@pytest.fixture
def late_clip(meeting_folder: Path) -> Path:
    """The clip the start noted as it closed the OBS it gave up on, where OBS wrote it."""
    clip = meeting_folder.parent / LATE_CLIP_NAME
    clip.write_bytes(LATE_CLIP_BYTES)
    return clip


def status_with_a_late_clip(folder: Path, late_clip: Path) -> SessionStatus:
    """Return the status of a session whose start asked OBS to record, gave it up, and noted its late clip."""
    status = crashed_status(folder, mode="audio")
    status.is_obs_asked_to_record = True
    status.late_video_file = str(late_clip)
    return status


def test_the_late_clip_the_status_names_is_renamed_into_the_meeting_folder(
    paths, meeting_folder, video_file, late_clip
) -> None:
    # The report is the user's own OBS's, naming its own recording: it is never read for this clip's name, and its
    # file is not touched. Only the file the status names is moved, by a rename.
    users_obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    clip_inode = late_clip.stat().st_ino
    collected = recovery_for(paths, users_obs).collect(status_with_a_late_clip(meeting_folder, late_clip))
    meeting_video = meeting_folder / f"{MEETING_NAME}.mp4"
    assert collected == CollectedVideo()
    assert meeting_video.read_bytes() == LATE_CLIP_BYTES
    assert meeting_video.stat().st_ino == clip_inode
    assert not late_clip.exists()
    assert video_file.read_bytes() == VIDEO_BYTES
    assert not paths.obs_command_file.exists()


def test_the_late_clip_is_collected_without_any_report_of_obs(paths, meeting_folder, late_clip) -> None:
    recovery = CrashedVideo(paths, close_obs=lambda: True, clock=lambda: 0.0, sleep=lambda _seconds: None)
    collected = recovery.collect(status_with_a_late_clip(meeting_folder, late_clip))
    assert collected == CollectedVideo()
    assert (meeting_folder / f"{MEETING_NAME}.mp4").read_bytes() == LATE_CLIP_BYTES


def test_a_late_clip_a_rename_cannot_move_is_named_where_it_is(paths, meeting_folder, late_clip, monkeypatch) -> None:
    # Only a rename is tried, as for a video session's video.
    def rename_across_mount_points(_source, _target) -> None:
        raise OSError(errno.EXDEV, os.strerror(errno.EXDEV))

    monkeypatch.setattr(os, "rename", rename_across_mount_points)
    recovery = CrashedVideo(paths, close_obs=lambda: True, clock=lambda: 0.0, sleep=lambda _seconds: None)
    collected = recovery.collect(status_with_a_late_clip(meeting_folder, late_clip))
    assert collected == CollectedVideo(left_file=late_clip)
    assert late_clip.read_bytes() == LATE_CLIP_BYTES
    assert list(meeting_folder.iterdir()) == []


def test_a_late_clip_deleted_since_is_neither_collected_nor_named(paths, meeting_folder, video_file, late_clip) -> None:
    late_clip.unlink()
    users_obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    collected = recovery_for(paths, users_obs).collect(status_with_a_late_clip(meeting_folder, late_clip))
    assert collected == CollectedVideo()
    assert list(meeting_folder.iterdir()) == []
    assert video_file.read_bytes() == VIDEO_BYTES


def test_a_late_clip_is_not_collected_without_a_meeting_folder(paths, meeting_folder, late_clip) -> None:
    status = status_with_a_late_clip(meeting_folder, late_clip)
    status.folder = ""
    recovery = CrashedVideo(paths, close_obs=lambda: True, clock=lambda: 0.0, sleep=lambda _seconds: None)
    assert recovery.collect(status) == CollectedVideo()
    assert late_clip.read_bytes() == LATE_CLIP_BYTES


def test_locating_for_a_crashed_discard_never_touches_the_late_clip(
    paths, meeting_folder, video_file, late_clip
) -> None:
    # A crashed discard locates and never moves; the late clip stays where OBS wrote it, and is not named as found.
    users_obs = FakeObsScript(paths, video_file, recording=False, started_by_duotape=False)
    located = recovery_for(paths, users_obs).stop_and_locate(status_with_a_late_clip(meeting_folder, late_clip))
    assert located == LocatedVideo()
    assert late_clip.read_bytes() == LATE_CLIP_BYTES
    assert list(meeting_folder.iterdir()) == []
