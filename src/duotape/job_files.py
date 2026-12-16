"""Private job files: the work a unit is given, handed over in an owner-only file instead of its arguments.

Every local user can read a process's arguments, and a recording's path holds the meeting's title. A unit's
arguments carry only the path of a job file in the owner-only runtime folder; the unit reads the file once and
deletes it.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from duotape.runtime_paths import RuntimePaths

__all__ = ["JobFileError", "discard_private_job", "take_private_job", "write_private_job"]

LOGGER = logging.getLogger(__name__)
JOB_FILE_SUFFIX = ".json"
# Why a job file cannot be used.
NOT_A_JOB_PROBLEM = "the job file does not hold a job"
INCOMPLETE_JOB_PROBLEM = "the job file is incomplete"


class JobFileError(RuntimeError):
    """Raised when a job file is missing, unreadable or incomplete.

    The message may name the job file in the runtime folder, never the meeting.
    """


def write_private_job(paths: RuntimePaths, prefix: str, fields: Mapping[str, str]) -> Path:
    """Write fields to an owner-only file of its own in the runtime folder, and return the file's path.

    Parameters
    ----------
    paths
        The runtime folder the file goes into.
    prefix
        The start of the file's name, which says which unit the job is for.
    fields
        The job's named text values.

    Raises
    ------
    OSError
        If the file cannot be written; nothing is left behind, open or on disk.
    """
    job_text = json.dumps(dict(fields))
    # mkstemp creates the file owner-only, under a name no other job has.
    descriptor, job_file_name = tempfile.mkstemp(prefix=prefix, suffix=JOB_FILE_SUFFIX, dir=paths.root)
    job_file = Path(job_file_name)
    # BaseException, here and below, so an interrupt cleans up too; it is re-raised.
    try:
        job_handle = os.fdopen(descriptor, "w", encoding="utf-8")
    except BaseException:
        # Until fdopen succeeds, nothing else closes the descriptor.
        os.close(descriptor)
        job_file.unlink(missing_ok=True)
        raise
    try:
        with job_handle:
            job_handle.write(job_text)
    except BaseException:
        job_file.unlink(missing_ok=True)
        raise
    return job_file


def discard_private_job(job_file: Path) -> None:
    """Delete a job file no unit will read, and warn instead of raising when it cannot be deleted.

    ``job_units.start_job_unit`` calls it while it handles the error that stopped a unit from starting: a failed
    deletion must not take that error's place.

    Parameters
    ----------
    job_file
        The file `write_private_job` returned; a file already gone is not an error.
    """
    try:
        job_file.unlink(missing_ok=True)
    except OSError as err:
        # The job file's own path is in the runtime folder and says nothing of the meeting; the error's text is left
        # out, so nothing else can be named.
        LOGGER.warning("cannot delete the job file %s (%s); it stays in the runtime folder", job_file, err.strerror)


def take_private_job(job_file: Path, required_keys: Sequence[str]) -> dict[str, str]:
    """Read a job's fields and delete its file, whether or not it could be read.

    Parameters
    ----------
    job_file
        The file `write_private_job` returned.
    required_keys
        The names every valid job holds, each with a text value.

    Raises
    ------
    JobFileError
        If the file is missing or unreadable, is not a JSON object, lacks a required key, or holds a value that is
        not text.
    """
    try:
        job_text = job_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as err:
        raise JobFileError(f"cannot read the job file: {err}") from err
    finally:
        job_file.unlink(missing_ok=True)
    try:
        job_fields = json.loads(job_text)
    except ValueError as err:
        raise JobFileError(f"the job file is incomplete: {err}") from err
    if not isinstance(job_fields, dict):
        raise JobFileError(NOT_A_JOB_PROBLEM)
    missing_keys = [key for key in required_keys if key not in job_fields]
    if missing_keys:
        raise JobFileError(f'the job file has no "{missing_keys[0]}"')
    taken_fields = {key: job_fields[key] for key in required_keys}
    if not all(isinstance(value, str) for value in taken_fields.values()):
        raise JobFileError(INCOMPLETE_JOB_PROBLEM)
    return taken_fields
