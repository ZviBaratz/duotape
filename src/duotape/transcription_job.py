"""The transcription job: which recording to transcribe, in which language, handed over in an owner-only file.

The transcription unit waits up to two hours for the call to end before it starts, and every local user can read a
process's arguments. A recording's path holds the meeting's title, so the unit's arguments carry only the path of
a job file in the owner-only runtime folder. The job reads the file once and deletes it.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from duotape.job_files import JobFileError, take_private_job, write_private_job
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import BACKGROUND_JOB_NICENESS, TRANSCRIBE_UNIT_PREFIX, UnitError, start_transient_unit

__all__ = [
    "TRANSCRIBE_UNIT_PREFIX",
    "TranscriptionJob",
    "TranscriptionJobError",
    "launch_transcription_unit",
    "take_transcription_job",
    "write_transcription_job",
]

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
    start_unit: Callable[..., None] = start_transient_unit,
    wall_clock: Callable[[], float] = time.time,
) -> None:
    """Start the transcription of a recording in a unit of its own, after the call ends.

    Raises
    ------
    UnitError
        If the unit cannot start; its job file is deleted first.
    OSError
        If the job file cannot be written.
    """
    job_file = write_transcription_job(paths, TranscriptionJob(recording, language))
    transcribe_command = [str(launcher), "transcribe", "--job", str(job_file), "--wait-for-call-end", "--notify"]
    try:
        start_unit(
            f"{TRANSCRIBE_UNIT_PREFIX}{int(wall_clock())}",
            transcribe_command,
            properties=[f"Nice={BACKGROUND_JOB_NICENESS}"],
            environment=environment,
            description="duotape local transcription",
        )
    except UnitError:
        job_file.unlink(missing_ok=True)
        raise
