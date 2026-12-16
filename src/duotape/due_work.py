"""Marks of the work due in a meeting folder: a transcript or a listening copy that a job has yet to make.

The supervisor writes a mark in the meeting folder before it starts a job. The job counts an attempt on it when it
begins its work, and removes it once its output is written or its failure reported. A job that a logout, a power-off
or a crash cut short leaves its mark behind, so the work can be found again. Each kind of job has a mark of its own,
so two jobs never write one file; another kind is one more ``DueKind`` and one more name in ``DUE_MARK_NAMES``.

A mark is a small owner-only JSON file, hidden in the meeting folder it belongs to, so it goes where the folder goes:
a deleted folder takes its mark along, and a renamed one keeps it. It holds the recording's name inside the folder,
which the folder's own name already carries, never a path; a transcript's mark also holds the spoken language.

A mark must never cost the job it marks: the supervisor writes it, and the job counts and removes it, through
``touch_a_mark_without_costing_the_job``, which only logs a failure.
"""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import TypeAlias, TypeGuard

from duotape.config import is_language_code
from duotape.fs_utils import atomic_write_text

__all__ = [
    "DUE_MARK_VERSION",
    "LISTENING_COPY_DUE_MARK_NAME",
    "MAX_DUE_MARK_BYTES",
    "MAX_JOB_ATTEMPTS",
    "TRANSCRIPT_DUE_MARK_NAME",
    "DueKind",
    "DueMark",
    "DueMarkReading",
    "InvalidMark",
    "UnknownVersion",
    "clear_due_mark",
    "count_attempt",
    "due_recording",
    "read_due_mark",
    "touch_a_mark_without_costing_the_job",
    "write_due_mark",
]

# The version this duotape writes. A mark of a later version was written by a newer duotape, and is left alone.
DUE_MARK_VERSION = 1
# How many runs of a job may begin their work on one mark; a mark counted this often is given up.
MAX_JOB_ATTEMPTS = 3
TRANSCRIPT_DUE_MARK_NAME = ".transcript-due.json"
LISTENING_COPY_DUE_MARK_NAME = ".listening-copy-due.json"
# A mark holds one file name, a language code and two numbers; a file larger than this is not one.
MAX_DUE_MARK_BYTES = 4 * 1024
VERSION_KEY = "version"
RECORDING_KEY = "recording"
LANGUAGE_KEY = "language"
ATTEMPTS_KEY = "attempts"
# Read only, never through a link, never waiting for a writer of a FIFO found in its place, never inherited.
DUE_MARK_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
# Names that are not a file inside the folder, whatever else they hold.
NAMES_THAT_ARE_NO_FILE = frozenset({"", ".", ".."})
NAME_SEPARATORS = ("/", "\0")
# Why a mark cannot be used (``InvalidMark.reason``), naming no path.
LINK_MARK_PROBLEM = "it is a link"
IRREGULAR_MARK_PROBLEM = "it is not a regular file"
NOT_JSON_MARK_PROBLEM = "it is not JSON"
NOT_AN_OBJECT_MARK_PROBLEM = "it is not a JSON object"
NO_VERSION_MARK_PROBLEM = "it has no version"
RECORDING_NOT_TEXT_PROBLEM = "its recording is not text"
ATTEMPTS_NOT_WHOLE_PROBLEM = "its attempts are not a whole number"
LANGUAGE_NOT_TEXT_PROBLEM = "its language is not text"
RECORDING_OUTSIDE_FOLDER_PROBLEM = "its recording is not a file name inside the meeting folder"
NEGATIVE_ATTEMPTS_PROBLEM = "its attempts are negative"
NOT_A_LANGUAGE_CODE_PROBLEM = "its language is not a language code"


class DueKind(StrEnum):
    """Which job's work a mark says is due."""

    TRANSCRIPT = "transcript"
    LISTENING_COPY = "listening-copy"


# The hidden file each kind of mark is kept in, inside the meeting folder.
DUE_MARK_NAMES: Mapping[DueKind, str] = {
    DueKind.TRANSCRIPT: TRANSCRIPT_DUE_MARK_NAME,
    DueKind.LISTENING_COPY: LISTENING_COPY_DUE_MARK_NAME,
}
# The kinds whose job needs a spoken language, which their marks hold.
KINDS_WITH_A_LANGUAGE = frozenset({DueKind.TRANSCRIPT})


@dataclass(frozen=True)
class DueMark:
    """The work a mark says is due.

    Attributes
    ----------
    recording_name
        The file the job works on, as a name inside the meeting folder: ``<stem>.mka``, or ``<stem>.mp4`` for the
        transcript of a recording without its separate-track audio.
    language
        The spoken language of a transcript; None in the mark of a kind that needs none.
    attempts
        How many runs of the job have begun their work on it.
    """

    recording_name: str
    language: str | None = None
    attempts: int = 0


@dataclass(frozen=True)
class InvalidMark:
    """A mark that cannot be used: unreadable as a mark, or a link, or not a regular file.

    Attributes
    ----------
    reason
        What is wrong with it, for a log line; it names no path.
    """

    reason: str


@dataclass(frozen=True)
class UnknownVersion:
    """A mark of a version this duotape does not know, written by a newer one; it is left alone.

    Attributes
    ----------
    version
        The mark's version.
    """

    version: int


# What reading a mark finds: the due work, a mark that cannot be used, a newer duotape's mark, or none (None).
DueMarkReading: TypeAlias = DueMark | InvalidMark | UnknownVersion | None


def due_mark_path(folder: Path, kind: DueKind) -> Path:
    """Return the file that holds a kind of mark in a meeting folder.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.
    """
    return folder / DUE_MARK_NAMES[kind]


def write_due_mark(folder: Path, kind: DueKind, mark: DueMark) -> None:
    """Write (or replace) a mark in a meeting folder, owner-only and atomically.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.
    mark
        The due work.

    Raises
    ------
    ValueError
        If the mark could not be read back: its recording is not a name inside the folder, its attempts are
        negative, or it lacks a language its kind needs or holds one its kind does not.
    OSError
        If the folder is not writable or the disk is full; nothing is left behind.
    """
    problem = _mark_problem(kind, mark)
    if problem is not None:
        raise ValueError(f"not a valid {kind} mark: {problem}")
    mark_fields: dict[str, object] = {
        VERSION_KEY: DUE_MARK_VERSION,
        RECORDING_KEY: mark.recording_name,
        ATTEMPTS_KEY: mark.attempts,
    }
    if kind in KINDS_WITH_A_LANGUAGE:
        mark_fields[LANGUAGE_KEY] = mark.language
    atomic_write_text(due_mark_path(folder, kind), json.dumps(mark_fields))


def read_due_mark(folder: Path, kind: DueKind) -> DueMarkReading:
    """Read a mark in a meeting folder, telling "none", "unusable" and "newer" apart.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.

    Returns
    -------
    DueMarkReading
        The due work; ``InvalidMark`` when the file is a link, not a regular file, larger than
        ``MAX_DUE_MARK_BYTES``, not a JSON object, or lacks a valid field; ``UnknownVersion`` for a newer duotape's
        mark; None when there is no mark, or no folder.

    Raises
    ------
    OSError
        If the mark is there but cannot be read (no permission, an I/O error).
    """
    try:
        mark_content = _read_mark_content(due_mark_path(folder, kind))
    except (FileNotFoundError, NotADirectoryError):
        return None
    if isinstance(mark_content, InvalidMark):
        return mark_content
    return _parse_mark(kind, mark_content)


def count_attempt(folder: Path, kind: DueKind) -> DueMark | None:
    """Count one more attempt on a mark, as a run of its job begins its work.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.

    Returns
    -------
    DueMark | None
        The mark as counted; None when there is no mark to count, or one that cannot be used or is of a newer
        version, which is left as it was.

    Raises
    ------
    OSError
        If the mark cannot be read or written.
    """
    reading = read_due_mark(folder, kind)
    if not isinstance(reading, DueMark):
        return None
    counted_mark = replace(reading, attempts=reading.attempts + 1)
    write_due_mark(folder, kind, counted_mark)
    return counted_mark


def clear_due_mark(folder: Path, kind: DueKind) -> None:
    """Remove a mark, once its work is done or given up; a mark or a folder that is gone already is fine.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.

    Raises
    ------
    OSError
        If the mark cannot be removed (the folder is not writable, or the mark is a folder).
    """
    due_mark_path(folder, kind).unlink(missing_ok=True)


def touch_a_mark_without_costing_the_job(
    mark_operation: Callable[[], object], *, kind: DueKind, failure_template: str, logger: logging.Logger
) -> None:
    """Write, count or remove a job's mark; a failure is only logged, since a mark must never cost the job it marks.

    No ``Exception`` reaches the caller; a stop signal's ``SystemExit`` still does. An OS error is a warning that gives
    its reason only; any other ``Exception`` is logged with its traceback.

    Parameters
    ----------
    mark_operation
        What to do to the mark, called once with no arguments; its result is ignored.
    kind
        Which job's mark, the only argument of ``failure_template``.
    failure_template
        The log message for a failure, with one ``%s`` for the kind; a warning adds ``: <reason>`` to it.
    logger
        The logger the failure is logged on, so each caller's lines keep the logger name they have always had.
    """
    try:
        mark_operation()
    except OSError as err:
        # The reason only: the error's own text names the meeting folder.
        reason_template = failure_template + ": %s"
        logger.warning(reason_template, kind, err.strerror)
    except Exception:  # noqa: BLE001  (fault isolation: a mark must never cost the job it marks)
        logger.exception(failure_template, kind)


def due_recording(folder: Path, mark: DueMark) -> Path | None:
    """Return the recording a mark names, when it is a regular file in the folder and not a link.

    Parameters
    ----------
    folder
        The meeting folder that holds the mark.
    mark
        The due work.

    Returns
    -------
    Path | None
        The recording; None when it is gone, is a link or anything but a regular file, cannot be looked at, or the
        mark's name is not a name inside the folder.
    """
    if not _is_a_name_inside_a_folder(mark.recording_name):
        return None
    recording = folder / mark.recording_name
    try:
        recording_mode = recording.lstat().st_mode
    except OSError:
        return None
    return recording if stat.S_ISREG(recording_mode) else None


def _read_mark_content(mark_file: Path) -> bytes | InvalidMark:
    """Return a mark file's bytes, or why they are not a mark's: a link, not a regular file, or too large.

    Parameters
    ----------
    mark_file
        The mark's file in the meeting folder.

    Raises
    ------
    FileNotFoundError
        If there is no mark (or no folder).
    OSError
        If the mark cannot be opened or read for another reason.
    """
    try:
        mark_descriptor = os.open(mark_file, DUE_MARK_OPEN_FLAGS)
    except OSError as err:
        # O_NOFOLLOW refuses a link with ELOOP.
        if err.errno == errno.ELOOP:
            return InvalidMark(LINK_MARK_PROBLEM)
        raise
    try:
        if not stat.S_ISREG(os.fstat(mark_descriptor).st_mode):
            return InvalidMark(IRREGULAR_MARK_PROBLEM)
        with open(mark_descriptor, "rb", closefd=False) as opened_mark:
            # One byte more than a mark may hold tells a mark of the largest size from a larger file.
            mark_content = opened_mark.read(MAX_DUE_MARK_BYTES + 1)
    finally:
        os.close(mark_descriptor)
    if len(mark_content) > MAX_DUE_MARK_BYTES:
        return InvalidMark(f"it is larger than {MAX_DUE_MARK_BYTES} bytes")
    return mark_content


def _parse_mark(kind: DueKind, mark_content: bytes) -> DueMark | InvalidMark | UnknownVersion:
    """Return the due work a mark's bytes hold, or why they hold none; a newer version's fields are not looked at."""
    try:
        mark_fields = json.loads(mark_content.decode("utf-8"))
    except (ValueError, RecursionError):
        # UnicodeDecodeError and JSONDecodeError are ValueErrors; RecursionError is JSON nested too deeply.
        return InvalidMark(NOT_JSON_MARK_PROBLEM)
    if not isinstance(mark_fields, dict):
        return InvalidMark(NOT_AN_OBJECT_MARK_PROBLEM)
    version = mark_fields.get(VERSION_KEY)
    if not _is_a_whole_number(version):
        return InvalidMark(NO_VERSION_MARK_PROBLEM)
    if version > DUE_MARK_VERSION:
        return UnknownVersion(version)
    if version != DUE_MARK_VERSION:
        return InvalidMark(f"no duotape writes version {version}")
    return _mark_from_fields(kind, mark_fields)


def _mark_from_fields(kind: DueKind, mark_fields: dict[str, object]) -> DueMark | InvalidMark:
    """Return the due work a current version's fields hold, or why they hold none."""
    recording_name = mark_fields.get(RECORDING_KEY)
    attempts = mark_fields.get(ATTEMPTS_KEY)
    # A kind that needs no language ignores one, so it is never a reason to throw its mark away.
    language = mark_fields.get(LANGUAGE_KEY) if kind in KINDS_WITH_A_LANGUAGE else None
    if not isinstance(recording_name, str):
        return InvalidMark(RECORDING_NOT_TEXT_PROBLEM)
    if not _is_a_whole_number(attempts):
        return InvalidMark(ATTEMPTS_NOT_WHOLE_PROBLEM)
    if language is not None and not isinstance(language, str):
        return InvalidMark(LANGUAGE_NOT_TEXT_PROBLEM)
    mark = DueMark(recording_name, language, attempts)
    problem = _mark_problem(kind, mark)
    if problem is not None:
        return InvalidMark(problem)
    return mark


def _mark_problem(kind: DueKind, mark: DueMark) -> str | None:
    """Return what makes a mark unusable for its kind, naming no path; None when it is usable."""
    if not _is_a_name_inside_a_folder(mark.recording_name):
        return RECORDING_OUTSIDE_FOLDER_PROBLEM
    if mark.attempts < 0:
        return NEGATIVE_ATTEMPTS_PROBLEM
    if kind not in KINDS_WITH_A_LANGUAGE:
        return None if mark.language is None else f"a {kind} mark holds no language"
    if mark.language is None or not is_language_code(mark.language):
        return NOT_A_LANGUAGE_CODE_PROBLEM
    return None


def _is_a_name_inside_a_folder(name: str) -> bool:
    """Return whether ``name`` names a file inside a folder: not empty, not ``.`` or ``..``, no path, and encodable."""
    has_a_separator = any(separator in name for separator in NAME_SEPARATORS)
    return name not in NAMES_THAT_ARE_NO_FILE and not has_a_separator and _is_encodable_as_a_file_name(name)


def _is_encodable_as_a_file_name(name: str) -> bool:
    """Return whether the filesystem encoding can turn ``name`` into bytes, as it can every file's name.

    A hand-edited mark's JSON can hold a lone surrogate, such as U+D800, that is none of the escapes ``os.fsdecode``
    makes of undecodable bytes; looking a file up by that name would raise ``UnicodeEncodeError``.
    """
    try:
        os.fsencode(name)
    except UnicodeEncodeError:
        return False
    return True


def _is_a_whole_number(value: object) -> TypeGuard[int]:
    """Return whether a JSON value is a whole number; ``true`` and ``false`` are not numbers here."""
    return isinstance(value, int) and not isinstance(value, bool)
