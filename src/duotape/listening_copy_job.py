"""The listening-copy job: what the listening-copy unit is given, handed over in an owner-only file.

The job names the recording to write a listening copy of (none, when the recording has no two tracks), the meeting
folder, and the "Saved" notification the unit shows again with its buttons. A copy started later, by the catch-up of
missed work, has no "Saved" notification to show again: it appears only as "Play" under "Recent recordings".

A recording's path holds the meeting's title, and every local user can read a process's arguments. The listening-copy
unit's arguments carry only the path of a job file in the owner-only runtime folder. The job reads the file once and
deletes it. The file also holds the "Saved" body, which is the folder's path and any problems: as private as the
folder itself, and owner-only like it.

The unit is named after the meeting folder, so a folder never has two listening-copy units at once.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from duotape.button_notice import ButtonNotice
from duotape.job_files import JobFileError, discard_private_job, take_private_job, write_private_job
from duotape.notifications import Urgency
from duotape.package_data import ICON_APP, ICON_WARNING
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import (
    BACKGROUND_JOB_NICENESS,
    LISTENING_COPY_UNIT_PREFIX,
    UnitError,
    UnitStarter,
    is_refused_unit_running,
    is_unit_loaded,
    job_unit_name,
    start_transient_unit,
)

__all__ = [
    "ListeningCopyJob",
    "LISTENING_COPY_UNIT_PREFIX",
    "NO_LISTENING_COPY_SUMMARY",
    "launch_listening_copy_unit",
    "take_listening_copy_job",
]

LOGGER = logging.getLogger(__name__)
JOB_FILE_PREFIX = "listening-copy-job-"
RECORDING_KEY = "recording"
FOLDER_KEY = "folder"
SAVED_SUMMARY_KEY = "saved_summary"
SAVED_BODY_KEY = "saved_body"
SAVED_ICON_KEY = "saved_icon"
SAVED_URGENCY_KEY = "saved_urgency"
SAVED_NOTIFICATION_ID_KEY = "saved_notification_id"
JOB_KEYS = (
    RECORDING_KEY,
    FOLDER_KEY,
    SAVED_SUMMARY_KEY,
    SAVED_BODY_KEY,
    SAVED_ICON_KEY,
    SAVED_URGENCY_KEY,
    SAVED_NOTIFICATION_ID_KEY,
)
# The only icons "Saved" has: the red recording icons belong to the recording states alone.
SAVED_ICONS = (ICON_APP, ICON_WARNING)
# The summary of every notification that says no listening copy is coming: from the supervisor, when the unit cannot
# start, and from the unit, when the copy fails.
NO_LISTENING_COPY_SUMMARY = "No listening copy"
# A job without a "Saved" notification writes these fields: an empty summary, which "Saved" never has, says there is
# none, and the notification id of a notification the server never kept.
NO_SAVED_SUMMARY = ""
NO_SAVED_NOTIFICATION_ID = 0
NO_SAVED_NOTICE_FIELDS = {
    SAVED_SUMMARY_KEY: NO_SAVED_SUMMARY,
    SAVED_BODY_KEY: "",
    SAVED_ICON_KEY: "",
    SAVED_URGENCY_KEY: "",
    SAVED_NOTIFICATION_ID_KEY: str(NO_SAVED_NOTIFICATION_ID),
}


@dataclass(frozen=True)
class ListeningCopyJob:
    """What the listening-copy unit does.

    Parameters
    ----------
    recording
        The saved ``.mka`` to write a listening copy of, or None when the recording has no two tracks: the unit then
        only shows the buttons.
    folder
        The meeting folder, which "Open folder" opens.
    saved_notice
        The "Saved" notification to show again with its buttons, in place of the one the supervisor showed; None for
        a copy the catch-up of missed work makes after the stop, which shows no "Saved" and serves no buttons.
    """

    recording: Path | None
    folder: Path
    saved_notice: ButtonNotice | None


def launch_listening_copy_unit(
    job: ListeningCopyJob,
    *,
    paths: RuntimePaths,
    launcher: Path,
    environment: Mapping[str, str],
    start_unit: UnitStarter = start_transient_unit,
    is_unit_loaded: Callable[[str], bool] = is_unit_loaded,
    wall_clock: Callable[[], float] = time.time,
) -> bool:
    """Start the listening-copy unit, which writes a recording's copy and shows "Saved" again with its buttons.

    The unit is named after the job's meeting folder. When systemd refuses it because a unit of that name is loaded,
    that unit already does the folder's job: nothing more is started, and nothing is raised.

    Parameters
    ----------
    job
        What the unit does; it reaches the unit only through a job file.
    paths
        The runtime folder the job file goes into.
    launcher
        The ``duotape`` launcher the unit runs.
    environment
        The variables the unit is given.
    start_unit
        Starts a transient unit; replaced in tests.
    is_unit_loaded
        Whether systemd holds a unit, asked after a refusal; replaced in tests.
    wall_clock
        The time in seconds, which names the unit when its folder cannot be looked at.

    Returns
    -------
    bool
        True when the unit was started; False when a unit of its name was loaded already, so nothing was.

    Raises
    ------
    UnitError
        If the unit cannot start and no unit of its name is loaded.
    OSError
        If the job file cannot be written, or systemd-run cannot be run (it is not executable, or the fork fails).

    Whenever the unit does not start, its job file is deleted before the error is raised or the call returns; a
    deletion that fails is logged as a warning, and the error that stopped the start is still the one raised.
    """
    job_fields = {
        # An empty recording means there is no copy to make.
        RECORDING_KEY: "" if job.recording is None else str(job.recording),
        FOLDER_KEY: str(job.folder),
        **_saved_notice_fields(job.saved_notice),
    }
    # Named before the job file is written: naming looks at the meeting folder, which can hang or be interrupted, and
    # nothing would delete a job file written before it.
    unit = job_unit_name(LISTENING_COPY_UNIT_PREFIX, job.folder, wall_clock=wall_clock)
    job_file = write_private_job(paths, JOB_FILE_PREFIX, job_fields)
    listening_copy_command = [str(launcher), "_listening-copy", "--job", str(job_file)]
    try:
        start_unit(
            unit,
            listening_copy_command,
            properties=[f"Nice={BACKGROUND_JOB_NICENESS}"],
            environment=environment,
            description="duotape listening copy",
        )
    except UnitError:
        # A refusal, a missing systemd-run, or a systemd-run that did not answer in time. After a refusal or a missing
        # systemd-run no unit reads this job file (one already running has its own); after a timeout a unit may have
        # started, and it will find no job.
        discard_private_job(job_file)
        if is_refused_unit_running(unit, is_unit_loaded):
            LOGGER.info("%s already runs; the folder's listening copy is not started twice", unit)
            return False
        raise
    except BaseException:
        # Whatever stopped the unit from starting (a systemd-run that cannot be executed, a failed fork, an interrupt),
        # no unit will read the job; it is re-raised.
        discard_private_job(job_file)
        raise
    return True


def _saved_notice_fields(saved_notice: ButtonNotice | None) -> dict[str, str]:
    """Return the job file's fields for a "Saved" notice, or the fields that say there is none.

    Parameters
    ----------
    saved_notice
        The "Saved" notification to show again, or None.
    """
    if saved_notice is None:
        return dict(NO_SAVED_NOTICE_FIELDS)
    return {
        SAVED_SUMMARY_KEY: saved_notice.summary,
        SAVED_BODY_KEY: saved_notice.body,
        SAVED_ICON_KEY: saved_notice.icon,
        SAVED_URGENCY_KEY: str(int(saved_notice.urgency)),
        SAVED_NOTIFICATION_ID_KEY: str(saved_notice.replaces_id),
    }


def take_listening_copy_job(job_file: Path) -> ListeningCopyJob:
    """Read a job and delete its file, whether or not it could be read.

    Parameters
    ----------
    job_file
        The file ``launch_listening_copy_unit`` wrote.

    Returns
    -------
    ListeningCopyJob
        The recording (None when its field is empty), the folder and the "Saved" notice (None when its summary is
        empty).

    Raises
    ------
    JobFileError
        If the file is missing or unreadable, lacks a field, names no folder, holds an id or an urgency that is not
        a whole number or an urgency, holds an icon "Saved" never has (a red one), or names a notification to show
        again without its summary.
    """
    job_fields = take_private_job(job_file, JOB_KEYS)
    folder_text = job_fields[FOLDER_KEY]
    if not folder_text:
        # Path("") would be Path("."), the working folder.
        raise JobFileError("the job file names no folder")
    recording_text = job_fields[RECORDING_KEY]
    return ListeningCopyJob(
        recording=Path(recording_text) if recording_text else None,
        folder=Path(folder_text),
        saved_notice=_read_saved_notice(job_fields),
    )


def _read_saved_notice(job_fields: Mapping[str, str]) -> ButtonNotice | None:
    """Return the "Saved" notice a job's fields hold; None when its summary is empty, as in a catch-up's job.

    Parameters
    ----------
    job_fields
        The job file's fields.

    Raises
    ------
    JobFileError
        If the id or the urgency is not a whole number or an urgency, the icon is one "Saved" never has, or the
        fields name a notification to show again without its summary.
    """
    if job_fields[SAVED_SUMMARY_KEY] == NO_SAVED_SUMMARY:
        # The other fields of a notice that is not there are not looked at, but a notification to replace must not
        # be named: no "Saved" without a summary was ever shown.
        if job_fields[SAVED_NOTIFICATION_ID_KEY] != str(NO_SAVED_NOTIFICATION_ID):
            raise JobFileError("the job file names a Saved notification without its summary")
        return None
    saved_icon = job_fields[SAVED_ICON_KEY]
    if saved_icon not in SAVED_ICONS:
        raise JobFileError("the job file has an icon that Saved never shows")
    try:
        saved_urgency = Urgency(int(job_fields[SAVED_URGENCY_KEY]))
        saved_notification_id = int(job_fields[SAVED_NOTIFICATION_ID_KEY])
    except ValueError as err:
        raise JobFileError("the job file has an id or an urgency that is not a number") from err
    return ButtonNotice(
        summary=job_fields[SAVED_SUMMARY_KEY],
        body=job_fields[SAVED_BODY_KEY],
        icon=saved_icon,
        urgency=saved_urgency,
        replaces_id=saved_notification_id,
    )
