"""What runs after a session ends, from the unit's ``ExecStopPost`` (so it runs even if the supervisor crashed).

It reports an unclean end. A session that left only the command line's "starting" mark ended before the supervisor
could write anything. systemd says which way, in the ``$SERVICE_RESULT`` it gives every ``ExecStopPost`` command:
``success`` when the unit ended by its own stop signal (a stop that landed while the supervisor was still being
loaded), anything else when it died by itself.

After an unclean end it also does what the supervisor's stop would have done with OBS (``crash_recovery``): it
stops OBS's recording and collects its file into the meeting folder before the report, and closes OBS after it. For
an audio-only session whose start gave OBS up, the file collected is the late clip its status names
(``late_video_file``), if any.

A session whose status says a discard was confirmed (``is_discard_requested``) is finished as a discard instead: its
files are deleted by ``discard.delete_recording_files`` (the video only once OBS confirmed its recording stopped, by a
fresh report or by no OBS being left after it was closed, and never moved), and the end is announced as a clean
discard's is, led by ``CRASHED_DISCARD_NOTE`` when anything is left. A discard whose start asked OBS to record and
then gave it up (``is_obs_asked_to_record`` with an audio status) is never called clean: OBS may have begun late, and
the discard neither deletes nor names a video for it, even the late clip the status may name.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path

from duotape.audio_recorder import ME_TRACK, THEM_TRACK
from duotape.config import VIDEO_MODE
from duotape.crash_recovery import CollectedVideo, CrashedVideo, LocatedVideo
from duotape.discard import CRASHED_DISCARD_NOTE, DiscardOutcome, delete_recording_files, discard_end_notice
from duotape.notifications import OneOffNotifier, Urgency, notify_once
from duotape.obs_stop import (
    NO_VIDEO_FILE_FOUND_AFTER_A_CRASH,
    OBS_MAY_BE_RECORDING_PROBLEM,
    OBS_STILL_OPEN_PROBLEM,
)
from duotape.package_data import ICON_IDLE, ICON_WARNING
from duotape.runtime_paths import RuntimePaths
from duotape.session_state import (
    CANCELLED_BODY,
    CANCELLED_SUMMARY,
    START_FAILED_SUMMARY,
    SessionPhase,
    SessionStatus,
    read_status,
    write_status,
)
from duotape.systemd_units import SESSION_UNIT

UNCLEAN_PHASES = (SessionPhase.STARTING, SessionPhase.RECORDING, SessionPhase.STOPPING)
SERVICE_RESULT_ENV_VAR = "SERVICE_RESULT"
STOPPED_ON_REQUEST_SERVICE_RESULT = "success"
# The summary of the notice shown when the session's unit ended before it saved cleanly.
UNCLEAN_END_SUMMARY = "Recording stopped unexpectedly"


def run_after_session(
    paths: RuntimePaths,
    *,
    environment: Mapping[str, str],
    crashed_video: CrashedVideo,
    notify: OneOffNotifier = notify_once,
) -> int:
    """Report a session that ended without reaching an end state of its own; return the exit code.

    A session whose status says a discard was confirmed is finished as a discard instead of being reported (see
    ``_finish_a_crashed_discard``).

    Parameters
    ----------
    paths
        The runtime files (the status, and the files shared with OBS).
    environment
        The after-session step's environment, in which systemd puts ``$SERVICE_RESULT``.
    crashed_video
        Collects the video (or, for a discard, locates it) and closes OBS. It has no default, so that no caller reaches
        a real OBS by leaving it out.
    notify
        Shows a notification (replaced in tests).

    Returns
    -------
    int
        Always 0.
    """
    status = read_status(paths.status_file)
    if status is None or status.phase not in UNCLEAN_PHASES:
        return 0
    if status.is_discard_requested:
        # Confirmed by the user before the stop began, so a crash never turns it back into a saved recording. It
        # closes OBS itself: whether OBS is gone is part of what decides whether the video may be deleted.
        _finish_a_crashed_discard(paths, status, crashed_video, notify)
        return 0
    status.phase = _unclean_end_phase(status.folder, environment)
    # Saved before the video is collected: on a network mount that stopped answering, collecting can hang until
    # systemd kills this step, which should then cost only the notification and closing OBS (the next start does).
    write_status(paths.status_file, status)
    collected_video = crashed_video.collect(status)
    _report_unclean_end(status.folder, status.phase, notify, collected_video)
    # Until OBS records, the status says audio, and OBS can take half a minute to load, so this runs whatever the
    # mode. It closes only an OBS in duotape's own unit, which an audio-only session never starts, and none while
    # OBS's report says it records.
    crashed_video.close_obs()
    return 0


def _finish_a_crashed_discard(
    paths: RuntimePaths, status: SessionStatus, crashed_video: CrashedVideo, notify: OneOffNotifier
) -> None:
    """Finish the discard a crash interrupted, by the same rules as the supervisor's, and say what is left.

    Parameters
    ----------
    paths
        The runtime files (the status, the level files, and the files shared with OBS).
    status
        The crashed session's status, with its discard confirmed.
    crashed_video
        Stops OBS's recording, says where its video is (it is never moved), and closes OBS.
    notify
        Shows the notification.
    """
    # Saved before anything is touched, as for a crash that is not a discard: a hung mount costs only the notice.
    status.phase = SessionPhase.CANCELLED
    status.warnings = [CRASHED_DISCARD_NOTE]
    write_status(paths.status_file, status)
    located_video = crashed_video.stop_and_locate(status)
    # As the supervisor does: stop, close OBS, then decide. A fresh report that says OBS is not recording confirms the
    # stop, and so does no OBS being left after closing it; a stale report alone confirms nothing.
    is_obs_gone = crashed_video.close_obs()
    is_stop_confirmed = located_video.is_stop_confirmed or is_obs_gone
    outcome = _delete_the_crashed_recording(paths, status, located_video, is_stop_confirmed)
    items_left = _items_left_by_a_crashed_discard(status, located_video, is_stop_confirmed, is_obs_gone, outcome)
    if status.folder and not Path(status.folder).exists():
        status.folder = ""  # `duotape status` must not point at a folder that is gone
    status.warnings = items_left
    write_status(paths.status_file, status)
    end_notice = discard_end_notice(items_left)
    notify(end_notice.summary, end_notice.body, end_notice.urgency, icon=end_notice.icon)


def _items_left_by_a_crashed_discard(
    status: SessionStatus,
    located_video: LocatedVideo,
    is_stop_confirmed: bool,
    is_obs_gone: bool,
    outcome: DiscardOutcome,
) -> list[str]:
    """Return what a crashed discard left, led by ``CRASHED_DISCARD_NOTE``; empty only when nothing is left.

    Parameters
    ----------
    status
        The crashed session's status.
    located_video
        Where the video is.
    is_stop_confirmed
        Whether OBS's recording is known to have stopped.
    is_obs_gone
        Whether no OBS was left in duotape's unit after closing it.
    outcome
        What the deletion left behind.

    Returns
    -------
    list[str]
        One sentence per item, in the supervisor's order: the note, then OBS's sentences (it may still be recording,
        when the stop is unconfirmed and no file is known; no video file was found; OBS is still open after a confirmed
        stop), then what the deletion left.

        OBS's sentences come when OBS was asked to record: in a video session, and in one whose start asked OBS and
        then gave it up (its status says audio, yet OBS may have begun late; no file is located for it, so the end
        says where to look). An OBS never asked to record holds nothing of the recording: it is named only as still
        open, when one is left after closing it (it keeps the microphone in use), and never while someone else's
        recording runs in it.
    """
    obs_items: list[str] = []
    is_obs_recording_by_hand = located_video.is_recording_started_by_hand
    if status.mode == VIDEO_MODE or status.is_obs_asked_to_record:
        if not is_stop_confirmed and located_video.file is None:
            obs_items.append(OBS_MAY_BE_RECORDING_PROBLEM)
        if located_video.file is None:
            obs_items.append(NO_VIDEO_FILE_FOUND_AFTER_A_CRASH)
        if is_stop_confirmed and not is_obs_gone and not is_obs_recording_by_hand:
            obs_items.append(OBS_STILL_OPEN_PROBLEM)
    elif not is_obs_gone and not is_obs_recording_by_hand:
        obs_items.append(OBS_STILL_OPEN_PROBLEM)
    items = [*obs_items, *outcome.left_behind]
    return [CRASHED_DISCARD_NOTE, *items] if items else []


def _delete_the_crashed_recording(
    paths: RuntimePaths, status: SessionStatus, located_video: LocatedVideo, is_stop_confirmed: bool
) -> DiscardOutcome:
    """Delete the crashed recording's own files by their known names (``discard.delete_recording_files``).

    Parameters
    ----------
    paths
        The runtime files, for the level files.
    status
        The crashed session's status, for the meeting folder.
    located_video
        Where OBS wrote the video.
    is_stop_confirmed
        Whether OBS's recording is known to have stopped: the video is deleted where it is only then, and only named
        otherwise.

    Returns
    -------
    DiscardOutcome
        What was left behind.
    """
    video_to_delete = located_video.file if is_stop_confirmed else None
    video_left_unconfirmed = None if is_stop_confirmed else located_video.file
    return delete_recording_files(
        Path(status.folder) if status.folder else None,
        video_to_delete,
        video_left_unconfirmed=video_left_unconfirmed,
        level_files=[paths.levels_file(THEM_TRACK), paths.levels_file(ME_TRACK)],
    )


def _unclean_end_phase(folder: str, environment: Mapping[str, str]) -> SessionPhase:
    """Return the phase a session ended in that never reached an end state of its own.

    Parameters
    ----------
    folder
        The meeting folder from the status, empty when the supervisor ended before it had one.
    environment
        The after-session step's environment, in which systemd puts ``$SERVICE_RESULT``.

    Returns
    -------
    SessionPhase
        Cancelled when it was stopped on request before it had a meeting folder (so before anything was recorded),
        failed otherwise.
    """
    # Only the command line's "starting" mark exists: the supervisor ended before it had a meeting folder.
    if not folder and environment.get(SERVICE_RESULT_ENV_VAR) == STOPPED_ON_REQUEST_SERVICE_RESULT:
        return SessionPhase.CANCELLED
    return SessionPhase.FAILED


def _report_unclean_end(
    folder: str, phase: SessionPhase, notify: OneOffNotifier, collected_video: CollectedVideo
) -> None:
    """Tell the user how a session ended that never reached an end state of its own.

    Parameters
    ----------
    folder
        The meeting folder from the status, empty when the supervisor ended before it had one.
    phase
        The phase it ended in (``_unclean_end_phase``).
    notify
        Shows the notification.
    collected_video
        Where the session's video ended up, so a video left outside the meeting folder can be named.
    """
    if folder:
        body = f"duotape exited before saving cleanly. What was recorded is in {folder}."
        if collected_video.left_file is not None:
            body += f" The screen video is still at {collected_video.left_file}."
        notify(UNCLEAN_END_SUMMARY, body, Urgency.CRITICAL, icon=ICON_WARNING)
    elif phase is SessionPhase.CANCELLED:
        notify(CANCELLED_SUMMARY, CANCELLED_BODY, icon=ICON_IDLE)
    else:
        notify(
            START_FAILED_SUMMARY,
            f"duotape stopped before it could record anything. See 'journalctl --user -u {SESSION_UNIT}'.",
            Urgency.CRITICAL,
            icon=ICON_WARNING,
        )
