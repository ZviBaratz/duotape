"""After a crash: stop OBS's recording, collect its video into the meeting folder, and close OBS.

A crashed discard stops OBS's recording and closes OBS, but never moves the video: ``CrashedVideo.stop_and_locate``
only finds it, and ``after_session`` deletes it or names it.

A clean stop does all three (``obs_stop.stop_obs_for_a_save``). After a crash the supervisor is gone, so the session
unit's ``ExecStopPost`` (``after_session``) does them instead. Without it, OBS records on until the control script finds
the heartbeat stale (15 s), its video stays where OBS wrote it under OBS's own name, and OBS stays open, hidden, until
the next start closes it (live check, 2026-11-30).

Like the rest of the after-session step it reads no settings: what it needs is in OBS's ``state.json`` and in the
session's status. Only a video session's OBS is stopped and its video located: a video start deletes the earlier
``state.json`` before it launches OBS, and its status says video as soon as OBS records, so the report is this
session's. Any OBS opened on duotape's scene collection runs the control script, so in an audio-only session the
report can be from an OBS someone opened by hand: it is read only to tell that such an OBS records now. A report OBS
no longer refreshes is from an OBS that is gone, and is not waited for.

An audio-only session whose start asked OBS to record and then gave it up may have a late clip: the seconds OBS
recorded after the start stopped waiting. The supervisor writes its name to the status as it closes that OBS, and
``collect`` renames that one file into the meeting folder. A crashed discard leaves it where it is.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from duotape.config import VIDEO_MODE
from duotape.fs_utils import atomic_write_text
from duotape.obs_backend import (
    OBS_EXIT_TIMEOUT_S,
    OBS_HIDDEN_EXIT_TIMEOUT_S,
    OBS_STATE_STALE_AFTER_S,
    OBS_WINDOW_SETTLE_S,
    POLL_INTERVAL_S,
    RECORDING_STOP_TIMEOUT_S,
    ObsScriptState,
    read_script_state,
)
from duotape.obs_leftover import LeftoverObs
from duotape.recording_folder import rename_video_into_meeting_folder
from duotape.runtime_paths import RuntimePaths
from duotape.session_state import SessionStatus

LOGGER = logging.getLogger(__name__)
STOP_ACTION = "stop"


@dataclass(frozen=True)
class CollectedVideo:
    """Where a crashed session's video was left, when it could not be moved into the meeting folder.

    Attributes
    ----------
    left_file
        The video where OBS wrote it, when it could not be collected; None otherwise.
    """

    left_file: Path | None = None


@dataclass(frozen=True)
class LocatedVideo:
    """Where a crashed session's video is, and what OBS's report says about its recording.

    Attributes
    ----------
    file
        The video where OBS wrote it; None when there is none of this session's.
    is_stop_confirmed
        Whether a report OBS still refreshes says its recording stopped (now, or after the stop command), or the
        recording is not this session's. False by default, so that "nothing is known" never reads as "stopped": OBS
        may still be writing.
    is_recording_reported
        Whether OBS's last report still says it records, after the stop command went unanswered or its report went
        stale. ``collect`` leaves such a file where it is.
    is_recording_started_by_hand
        Whether OBS records something someone else started: not this session's, so it is neither stopped nor named,
        and OBS being left open is not this session's to report.
    """

    file: Path | None = None
    is_stop_confirmed: bool = False
    is_recording_reported: bool = False
    is_recording_started_by_hand: bool = False


def close_leftover_obs() -> bool:
    """Close the OBS a session left open in duotape's unit, as the next start would; return whether none is left."""
    leftover_obs = LeftoverObs(
        clock=time.monotonic,
        sleep=time.sleep,
        exit_timeout_s=OBS_EXIT_TIMEOUT_S,
        hidden_exit_timeout_s=OBS_HIDDEN_EXIT_TIMEOUT_S,
        window_settle_s=OBS_WINDOW_SETTLE_S,
        poll_interval_s=POLL_INTERVAL_S,
    )
    return leftover_obs.close()


class CrashedVideo:
    """What a crashed session left in OBS: its recording, its video file, and OBS itself.

    Parameters
    ----------
    paths
        The runtime files shared with OBS's control script.
    close_obs
        Closes the OBS left open in duotape's unit, and returns whether none is left: ``close_leftover_obs``, or a
        fake in tests. It has no default, so that no caller reaches a real OBS by leaving it out.
    clock, sleep
        A monotonic clock and a sleep (replaced in tests).
    wall_clock
        Epoch seconds, to tell how old OBS's report is (replaced in tests).
    stop_timeout_s
        How long OBS may take to confirm that its recording stopped.
    """

    def __init__(
        self,
        paths: RuntimePaths,
        *,
        close_obs: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        stop_timeout_s: float = RECORDING_STOP_TIMEOUT_S,
    ) -> None:
        self._paths = paths
        self._close_obs = close_obs
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._stop_timeout_s = stop_timeout_s

    def collect(self, status: SessionStatus) -> CollectedVideo:
        """Stop the session's OBS recording, and move its video into the meeting folder.

        An audio-only session whose start gave OBS up may still have a late clip, which its status names
        (``late_video_file``): it is renamed into the meeting folder, as a video session's video is, if it still
        exists. OBS's report is never read for it (``_collect_the_late_clip``).

        Parameters
        ----------
        status
            The crashed session's status: its mode, start time and meeting folder, and any late clip.

        Returns
        -------
        CollectedVideo
            Where the video was left, when it is not in the meeting folder. Empty for a video moved into the meeting
            folder, for an audio-only session without a late clip, for a late clip deleted since, for a session
            without a meeting folder, for a recording someone started by hand that is still running, and for a file
            older than the session. A file that a rename cannot bring into the meeting folder (on another filesystem,
            say) is named where it is.
        """
        if status.mode != VIDEO_MODE and status.folder and status.late_video_file:
            return self._collect_the_late_clip(status)
        located_video = self.stop_and_locate(status)
        if located_video.file is None:
            return CollectedVideo()
        if located_video.is_recording_reported:
            # OBS may still be writing the file, or is gone: the file stays where it is, and is named.
            return CollectedVideo(left_file=located_video.file)
        # Only a rename: a copy of a long meeting could outlast the unit's stop timeout.
        collected_file = rename_video_into_meeting_folder(located_video.file, Path(status.folder))
        if collected_file is None:
            return CollectedVideo(left_file=located_video.file)
        return CollectedVideo()

    def _collect_the_late_clip(self, status: SessionStatus) -> CollectedVideo:
        """Rename the late clip an audio-only session's status names into the meeting folder, if it still exists.

        The clip is the one OBS's report named just after the start closed the OBS it gave up on, kept in the status
        then. The report now may be another OBS's, such as one the user records the screen in by hand, so it is not
        read: only the file the status names is touched. OBS may still hold it open, which a rename allows. Nothing
        is stopped: once the start gave OBS up no heartbeat came, so the control script stopped that recording within
        15 s, unless OBS's exit ended it sooner.

        Parameters
        ----------
        status
            The crashed session's status, with a meeting folder and a late clip.

        Returns
        -------
        CollectedVideo
            The clip where OBS wrote it, when a rename cannot bring it into the meeting folder; empty otherwise, also
            when it no longer exists (the user deleted it, say).
        """
        late_clip = Path(status.late_video_file)
        if not late_clip.exists():
            return CollectedVideo()
        # Only a rename, as for a video session's video.
        collected_file = rename_video_into_meeting_folder(late_clip, Path(status.folder))
        if collected_file is None:
            return CollectedVideo(left_file=late_clip)
        return CollectedVideo()

    def stop_and_locate(self, status: SessionStatus) -> LocatedVideo:
        """Stop the session's OBS recording, and say where its video is, without moving it.

        Parameters
        ----------
        status
            The crashed session's status: its mode, start time and meeting folder.

        Returns
        -------
        LocatedVideo
            The video where OBS wrote it, and what OBS's report says about its recording. No file for an
            audio-only session, for a session without a meeting folder, for a recording someone started by hand that
            is still running (``is_recording_started_by_hand``), and for a file not written since the session started.
            Nothing is confirmed unless a report OBS still refreshes says the recording stopped.

            An audio-only session's report may be an OBS's the user opened by hand, so nothing is stopped and no file
            is named, even when the session asked OBS to record before it gave OBS up. The late clip the start noted
            as it closed that OBS is in the status (``late_video_file``), which only ``collect`` reads: a crashed
            discard leaves it where it is. The report says only whether someone else's recording runs now, in an OBS
            still refreshing it, which is not the session's to report.
        """
        if not status.folder:
            return LocatedVideo()
        state = read_script_state(self._paths.obs_state_file)
        if state is None:
            return LocatedVideo()
        if status.mode != VIDEO_MODE:
            is_recording_started_by_hand = state.recording and not state.started_by_duotape and self._is_live(state)
            return LocatedVideo(
                is_stop_confirmed=is_recording_started_by_hand,
                is_recording_started_by_hand=is_recording_started_by_hand,
            )
        is_recording_reported = False
        is_stop_confirmed = self._is_live(state)
        if state.recording:
            if not state.started_by_duotape:
                # Not this session's recording: there is nothing of this session's to stop or to wait for.
                return LocatedVideo(is_stop_confirmed=True, is_recording_started_by_hand=True)
            stopped_state = self._stop_recording(state) if self._is_live(state) else None
            is_recording_reported = stopped_state is None
            is_stop_confirmed = stopped_state is not None
            if stopped_state is not None:
                state = stopped_state
        if not state.last_recording:
            return LocatedVideo(is_stop_confirmed=is_stop_confirmed, is_recording_reported=is_recording_reported)
        video_file = Path(state.last_recording)
        if not was_written_since(video_file, status.started_at):
            return LocatedVideo(is_stop_confirmed=is_stop_confirmed, is_recording_reported=is_recording_reported)
        return LocatedVideo(
            file=video_file, is_stop_confirmed=is_stop_confirmed, is_recording_reported=is_recording_reported
        )

    def close_obs(self) -> bool:
        """Close the OBS the session left open, unless it is still recording; return whether none is left."""
        state = read_script_state(self._paths.obs_state_file)
        if state is not None and state.recording and self._is_live(state):
            # Asked to close while it records, OBS asks whether to stop. The heartbeat stops the recording within
            # 15 s, and the next start closes that OBS.
            LOGGER.warning("OBS is still recording, so it is left open for the next start to close")
            return False
        return self._close_obs()

    def _is_live(self, state: ObsScriptState) -> bool:
        """Return whether OBS still refreshes its report, which it does every 2 s while it runs."""
        return self._wall_clock() - state.written_at <= OBS_STATE_STALE_AFTER_S

    def _stop_recording(self, state: ObsScriptState) -> ObsScriptState | None:
        """Ask OBS to stop recording, and return its report once it has; None if it does not confirm in time."""
        # The script ignores a command numbered at or below the last one it handled.
        stop_command = {"seq": state.seq_handled + 1, "action": STOP_ACTION}
        try:
            atomic_write_text(self._paths.obs_command_file, json.dumps(stop_command))
        except OSError as err:
            # The heartbeat still stops OBS within the wait below.
            LOGGER.warning("could not write the stop command for OBS: %s", err)
        deadline_s = self._clock() + self._stop_timeout_s
        while self._clock() < deadline_s:
            current_state = read_script_state(self._paths.obs_state_file)
            if current_state is not None and not current_state.recording:
                return current_state
            self._sleep(POLL_INTERVAL_S)
        LOGGER.warning("OBS did not confirm the stop within %.0f s", self._stop_timeout_s)
        return None


def was_written_since(video_file: Path, started_at: str) -> bool:
    """Return whether a file exists and was last written at or after a session's start.

    Parameters
    ----------
    video_file
        The file to examine.
    started_at
        The session's start, as its status gives it: local time, to the second.
    """
    try:
        session_start_s = datetime.fromisoformat(started_at).timestamp()
    except ValueError:
        LOGGER.warning("the session's start time %r cannot be read", started_at)
        return False
    try:
        last_written_s = video_file.stat().st_mtime
    except OSError:
        return False
    if last_written_s < session_start_s:
        LOGGER.info("%s was last written before this session started, so it is not this session's", video_file)
        return False
    return True
