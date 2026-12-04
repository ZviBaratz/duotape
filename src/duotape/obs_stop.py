"""OBS at the end of a recording: whether its stop is confirmed, what to say when it is not, and a discard's video.

The save path (``Session._stop_video``, and ``Session._collect_the_late_video`` for an OBS the start gave up on) and
a discard share the sentences and the test of a confirmed stop. A discard never moves or copies the video: it is
deleted where OBS wrote it once OBS has stopped (it handed the video back, its fresh report says it stopped, or it
exited), and only named while OBS may still be writing it. Nothing here moves, copies or deletes a file;
``discard.delete_recording_files`` deletes what this module decides.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from duotape.crash_recovery import was_written_since
from duotape.obs_backend import OBS_STATE_STALE_AFTER_S, ObsScriptState

# Said first, and only when it may be true: OBS neither confirmed the stop nor exited, and it is never killed.
OBS_MAY_BE_RECORDING_PROBLEM = "OBS may still be recording. Close it now."
# A crashed discard of a video recording that cannot say where the recordings folder is: the after-session step reads
# no settings (``cli.command_after_session``), so it points at the folder OBS records to instead of naming it.
NO_VIDEO_FILE_FOUND_AFTER_A_CRASH = "No video file was found; look in the folder OBS records to."
# OBS stopped recording but did not exit. It holds the microphone until it does; the next start finds it in duotape's
# unit and closes it (obs_leftover.py).
OBS_STILL_OPEN_PROBLEM = "OBS could not be closed. Close it yourself, or duotape closes it at the next start."


class ObsReport(Protocol):
    """An OBS backend's report: the control script's state file, readable even after OBS has gone."""

    def read_state(self) -> ObsScriptState | None:
        """Return the control script's last report, or None when there is none."""


class ObsToClose(ObsReport, Protocol):
    """An OBS backend that can close OBS, as a start that gives OBS up does."""

    def shutdown(self) -> bool:
        """Close OBS; return whether it has exited."""
        ...


class ObsToStop(ObsToClose, Protocol):
    """What a discard needs of the session's OBS backend (``obs_backend.ObsBackend``)."""

    def stop_recording(self) -> Path | None:
        """Stop OBS's recording; return its video, or None when OBS did not confirm the stop."""


def no_video_file_problem(recordings_dir: Path) -> str:
    """Return the problem that says no video file was found, and where to look for one (OBS writes there)."""
    return f"No video file was found; look in {recordings_dir}."


def video_not_moved_problem(video: Path) -> str:
    """Return the problem that says a save could not move the video into the meeting folder, and where it still is."""
    return f"The video could not be moved; it is still at {video}."


def has_obs_confirmed_the_stop(state: ObsScriptState | None, now: datetime) -> bool:
    """Return whether OBS itself reports, in a report fresh enough to trust, that it is no longer recording.

    Parameters
    ----------
    state
        OBS's last report, or None when there is none.
    now
        The wall clock now, to tell how old the report is.
    """
    if state is None:
        return False
    state_age_s = now.timestamp() - state.written_at
    return not state.recording and state_age_s <= OBS_STATE_STALE_AFTER_S


def is_a_recording_started_by_hand(state: ObsScriptState | None, now: datetime) -> bool:
    """Return whether a report fresh enough to trust says OBS records, and not because duotape asked it to.

    Someone records by hand in the OBS that refreshes the shared report, which may be an OBS of the user's own: such an
    OBS is never named, and its recording is never taken for this one's.

    Parameters
    ----------
    state
        OBS's last report, or None when there is none.
    now
        The wall clock now, to tell how old the report is.
    """
    if state is None:
        return False
    state_age_s = now.timestamp() - state.written_at
    return state.recording and not state.started_by_duotape and state_age_s <= OBS_STATE_STALE_AFTER_S


def this_recordings_video(state: ObsScriptState | None, started_at: str) -> Path | None:
    """Return the video OBS last reported, if it was written since this recording began; None otherwise.

    An older file is another recording's, which a discard never names or deletes.

    Parameters
    ----------
    state
        OBS's last report, or None when there is none.
    started_at
        The recording's start, as its status gives it.
    """
    if state is None or not state.last_recording:
        return None
    reported_video = Path(state.last_recording)
    return reported_video if was_written_since(reported_video, started_at) else None


@dataclass(frozen=True)
class VideoToDiscard:
    """Where a discarded recording's video is once OBS has stopped, and what else the user must be told about it.

    Attributes
    ----------
    file_to_delete
        The video, once OBS has stopped (it confirmed the stop, or it exited): deleted where OBS wrote it, never moved.
    file_left_unconfirmed
        The video, when OBS neither confirmed the stop nor exited: OBS may still be writing it, so it is only named.
    problems
        What else is left, most urgent first: that OBS may still be recording (only when its stop is unconfirmed),
        that no video was found and where to look, or that OBS stopped but could not be closed.
    """

    file_to_delete: Path | None = None
    file_left_unconfirmed: Path | None = None
    problems: tuple[str, ...] = ()


def decide_the_video_to_discard(
    video: Path | None, *, has_obs_confirmed_the_stop: bool, has_exited: bool, recordings_dir: Path
) -> VideoToDiscard:
    """Decide what a discard does with OBS's video, by the save path's test of a confirmed stop.

    Parameters
    ----------
    video
        This recording's video: the one OBS handed back, or the one it reported if written since the recording began.
    has_obs_confirmed_the_stop
        Whether OBS handed the video back, or its fresh report says it stopped.
    has_exited
        Whether OBS exited when it was asked to close.
    recordings_dir
        Where OBS writes, named when no video is known.

    Returns
    -------
    VideoToDiscard
        After a confirmed stop (OBS confirmed it, or exited), the video to delete; otherwise the video only to name.
        With no video known, the problems say where to look, after "OBS may still be recording" when the stop is
        unconfirmed; "OBS could not be closed" follows when OBS confirmed the stop but did not exit.
    """
    is_stop_confirmed = has_obs_confirmed_the_stop or has_exited
    problems: list[str] = []
    if video is None and not is_stop_confirmed:
        problems.append(OBS_MAY_BE_RECORDING_PROBLEM)
    if video is None:
        problems.append(no_video_file_problem(recordings_dir))
    if has_obs_confirmed_the_stop and not has_exited:
        problems.append(OBS_STILL_OPEN_PROBLEM)
    if is_stop_confirmed:
        return VideoToDiscard(file_to_delete=video, problems=tuple(problems))
    return VideoToDiscard(file_left_unconfirmed=video, problems=tuple(problems))


@dataclass(frozen=True)
class GivenUpObs:
    """An OBS a video start asked to record, then gave up waiting for and closed: it may have begun recording late.

    Its report is a shared file: any OBS that loads the control script rewrites it, such as one the user opens by hand
    to record the screen once told the video is unavailable. So only the report read just after the start closed this
    OBS names this recording's video (``close_a_given_up_obs``); a later one may name the user's recording.

    Attributes
    ----------
    has_exited
        Whether OBS exited when the start closed it: what ``shutdown()`` returned then.
    report
        Its backend. Read again at the end only when OBS did not exit, and only to tell what to say of that OBS: never
        for a file name.
    video_at_close
        This recording's video as the report read just after the start closed OBS named it; or None. A discard
        deletes it only after an exit, and otherwise only names it; a save moves it into the meeting folder.
    """

    has_exited: bool
    report: ObsReport
    video_at_close: Path | None = None

    @property
    def has_a_video_to_delete(self) -> bool:
        """Whether a discard deletes a video of this OBS: only one it named as it exited."""
        return self.has_exited and self.video_at_close is not None


def close_a_given_up_obs(obs: ObsToClose, *, started_at: str) -> GivenUpObs:
    """Close an OBS the start asked to record and then gave up on, noting the video its report names just after.

    Parameters
    ----------
    obs
        The OBS backend the start gave up on.
    started_at
        The recording's start, as its status gives it.

    Returns
    -------
    GivenUpObs
        Whether OBS exited, and this recording's video as the report read just after closing it named it.
    """
    has_exited = obs.shutdown()
    # Read once, now, whether or not OBS exited: after an exit this is its last report, and any later one may be
    # another OBS's, such as one the user records the screen in by hand.
    video_at_close = this_recordings_video(obs.read_state(), started_at)
    return GivenUpObs(has_exited=has_exited, report=obs, video_at_close=video_at_close)


def stop_obs_for_a_discard(
    obs: ObsToStop, *, started_at: str, recordings_dir: Path, now: Callable[[], datetime]
) -> VideoToDiscard:
    """Stop OBS's recording and close OBS for a discard, then decide what to do with its video, which stays put.

    OBS is asked to stop, then to close (so whether it exited is known), before anything is decided; it is closed even
    when the stop raises. A video handed back at the stop counts only if it exists. When neither the stop nor the
    report read before closing names this recording's video, the report is read again after closing: OBS may name its
    file only as its recording stops.

    Parameters
    ----------
    obs
        The session's OBS backend.
    started_at
        The recording's start, as its status gives it.
    recordings_dir
        Where OBS writes, named when no video is known.
    now
        The wall clock, to tell how old OBS's report is.

    Returns
    -------
    VideoToDiscard
        What ``decide_the_video_to_discard`` decides.
    """
    try:
        handed_back_video = obs.stop_recording()
        # Read before OBS is asked to close, as the save path reads it: its report is fresh only while it runs.
        state_before_closing = obs.read_state()
        has_reported_the_stop = has_obs_confirmed_the_stop(state_before_closing, now())
        has_confirmed_the_stop = handed_back_video is not None or has_reported_the_stop
        # As on the save path, a hand-back confirms the stop, but only a file that exists is a video to delete.
        is_handed_back_video_on_disk = handed_back_video is not None and handed_back_video.exists()
        existing_handed_back_video = handed_back_video if is_handed_back_video_on_disk else None
        video = existing_handed_back_video or this_recordings_video(state_before_closing, started_at)
    finally:
        has_exited = obs.shutdown()
    if video is None:
        video = this_recordings_video(obs.read_state(), started_at)
    return decide_the_video_to_discard(
        video, has_obs_confirmed_the_stop=has_confirmed_the_stop, has_exited=has_exited, recordings_dir=recordings_dir
    )


def find_the_video_of_a_given_up_obs(given_up_obs: GivenUpObs, *, recordings_dir: Path) -> VideoToDiscard:
    """Decide what a discard does with the video of an OBS the start asked to record, then gave up on and closed.

    OBS may have begun recording after the start stopped waiting, so a short video may be on disk. Only OBS's exit
    when the start closed it confirms that it writes nothing more: its report from the give-up said it had not begun,
    which says nothing about a recording that began after. The video is the one noted as the start closed OBS, deleted
    only when OBS exited then and otherwise only named. The report is not read again: by now it may name a recording
    the user made by hand.

    Parameters
    ----------
    given_up_obs
        The OBS the start gave up on.
    recordings_dir
        Where OBS writes, named when no video is known.

    Returns
    -------
    VideoToDiscard
        What ``decide_the_video_to_discard`` decides; never nothing, since a video may exist.
    """
    return decide_the_video_to_discard(
        given_up_obs.video_at_close,
        has_obs_confirmed_the_stop=False,
        has_exited=given_up_obs.has_exited,
        recordings_dir=recordings_dir,
    )
