"""The transcription job: which recording to transcribe, in which language, handed over in an owner-only file.

The transcription unit waits up to two hours for the call to end before it starts, and every local user can read a
process's arguments. A recording's path holds the meeting's title, so the unit's arguments carry only the path of
a job file in the owner-only runtime folder. The job reads the file once and deletes it.

The unit is named after the meeting folder, so a recording is never transcribed by two units at once.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from duotape.job_files import JobFileError, discard_private_job, take_private_job, write_private_job
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import (
    BACKGROUND_JOB_NICENESS,
    TRANSCRIBE_UNIT_PREFIX,
    UnitError,
    UnitStarter,
    is_refused_unit_running,
    is_unit_loaded,
    job_unit_name,
    start_transient_unit,
)

__all__ = [
    "TRANSCRIBE_UNIT_PREFIX",
    "TranscriptionJob",
    "TranscriptionJobError",
    "launch_transcription_unit",
    "take_transcription_job",
    "write_transcription_job",
]

LOGGER = logging.getLogger(__name__)
JOB_FILE_PREFIX = "transcription-job-"
RECORDING_KEY = "recording"
LANGUAGE_KEY = "language"


# The transcription unit's job file raises the shared error, under the name its callers know.
TranscriptionJobError = JobFileError


@dataclass(frozen=True)
class TranscriptionJob:
    """One recording to transcribe, and its spoken language."""

    recording: Path
    language: str


def write_transcription_job(paths: RuntimePaths, job: TranscriptionJob) -> Path:
    """Write a job to an owner-only file of its own in the runtime folder, and return the file's path.

    Raises
    ------
    OSError
        If the file cannot be written; nothing is left behind.
    """
    job_fields = {RECORDING_KEY: str(job.recording), LANGUAGE_KEY: job.language}
    return write_private_job(paths, JOB_FILE_PREFIX, job_fields)


def take_transcription_job(job_file: Path) -> TranscriptionJob:
    """Read a job and delete its file, whether or not it could be read.

    Raises
    ------
    TranscriptionJobError
        If the file is missing, or does not name a recording and a language.
    """
    job_fields = take_private_job(job_file, (RECORDING_KEY, LANGUAGE_KEY))
    return TranscriptionJob(Path(job_fields[RECORDING_KEY]), job_fields[LANGUAGE_KEY])


def launch_transcription_unit(
    recording: Path,
    language: str,
    *,
    paths: RuntimePaths,
    launcher: Path,
    environment: Mapping[str, str],
    start_unit: UnitStarter = start_transient_unit,
    is_unit_loaded: Callable[[str], bool] = is_unit_loaded,
    wall_clock: Callable[[], float] = time.time,
) -> bool:
    """Start the transcription of a recording in a unit of its own, after the call ends.

    The unit is named after the recording's meeting folder. When systemd refuses it because a unit of that name is
    loaded, that unit already transcribes the recording: nothing more is started, and nothing is raised.

    Parameters
    ----------
    recording
        The recording to transcribe; it reaches the unit only through a job file.
    language
        The spoken language.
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
    # Named before the job file is written: naming looks at the meeting folder, which can hang or be interrupted, and
    # nothing would delete a job file written before it.
    unit = job_unit_name(TRANSCRIBE_UNIT_PREFIX, recording.parent, wall_clock=wall_clock)
    job_file = write_transcription_job(paths, TranscriptionJob(recording, language))
    transcribe_command = [str(launcher), "transcribe", "--job", str(job_file), "--wait-for-call-end", "--notify"]
    try:
        start_unit(
            unit,
            transcribe_command,
            properties=[f"Nice={BACKGROUND_JOB_NICENESS}"],
            environment=environment,
            description="duotape local transcription",
        )
    except UnitError:
        # A refusal, a missing systemd-run, or a systemd-run that did not answer in time. After a refusal or a missing
        # systemd-run no unit reads this job file (one already running has its own); after a timeout a unit may have
        # started, and it will find no job.
        discard_private_job(job_file)
        if is_refused_unit_running(unit, is_unit_loaded):
            LOGGER.info("%s already runs; the recording is not transcribed twice", unit)
            return False
        raise
    except BaseException:
        # Whatever stopped the unit from starting (a systemd-run that cannot be executed, a failed fork, an interrupt),
        # no unit will read the job; it is re-raised.
        discard_private_job(job_file)
        raise
    return True
