"""Private job files: the work a unit is given, handed over in an owner-only file instead of its arguments.

Every local user can read a process's arguments, and a recording's path holds the meeting's title. A unit's
arguments carry only the path of a job file in the owner-only runtime folder; the unit reads the file once and
deletes it.
"""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path

from duotape.runtime_paths import RuntimePaths

__all__ = ["JobFileError", "take_private_job", "write_private_job"]

JOB_FILE_SUFFIX = ".json"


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
        raise JobFileError("the job file does not hold a job")
    missing_keys = [key for key in required_keys if key not in job_fields]
    if missing_keys:
        raise JobFileError(f'the job file has no "{missing_keys[0]}"')
    taken_fields = {key: job_fields[key] for key in required_keys}
    if not all(isinstance(value, str) for value in taken_fields.values()):
        raise JobFileError("the job file is incomplete")
    return taken_fields
