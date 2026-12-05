"""The transcription's work folder, and the removal of those that killed transcriptions left behind.

A transcription extracts each side's audio into a hidden work folder in the meeting folder (``.transcribe-`` and
eight random characters), for whisper.cpp to read, and removes it when it ends, whether it succeeds or not. A
transcription that is killed (SIGKILL, an out-of-memory kill, a power-off, a closed terminal) never gets to remove it,
so the folder, with the copy of the meeting's audio it may hold, would stay for good.

So a run holds an exclusive ``flock`` on its own work folder for as long as it runs, and the kernel lets go of it
when the process ends, however it ends. Before a run makes its own folder, it removes each work folder in the meeting
folder whose lock it can take: no live run holds that one. The catch-up of missed work (``catch_up.py``) does the
same in every meeting folder, for the recordings that are never transcribed again. The transcription turn
(``transcription_turn.py``) cannot tell a leftover from a live run's folder, because ``duotape transcribe`` typed in a
terminal takes no turn.

Only a real folder, owned by this user, whose name is one ``tempfile.mkdtemp`` makes from the prefix, is taken for a
work folder: ``duotape transcribe ~/call.wav`` looks in the home folder, where ``.transcribe-models`` may be anything.

A run's new folder can be seen before it is locked, and another run looking for leftovers in that moment can take it
for one. So once a run holds its lock, it checks that the folder's name still names the folder it locked, and makes
another when it does not. The run keeps a descriptor of its meeting folder, so its work folder is removed at the end
even if the meeting folder was moved or renamed meanwhile.

The locks are the kernel's, so they keep apart the runs of one computer only: a run on another computer that shares
the folder does not see them (NFS, for one, keeps a folder's ``flock`` on the computer that takes it). A folder whose
lock cannot be taken for another reason than a hold is never removed, and a run that cannot lock its own folder goes
on without the lock.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path

__all__ = [
    "WORK_FOLDER_ATTEMPTS",
    "WORK_FOLDER_NAME_PATTERN",
    "WORK_FOLDER_PREFIX",
    "hold_work_folder",
    "remove_leftover_work_folders",
]

LOGGER = logging.getLogger(__name__)
WORK_FOLDER_PREFIX = ".transcribe-"
# What tempfile.mkdtemp makes from the prefix: 8 characters of its alphabet, "a" to "z", "0" to "9" and "_".
WORK_FOLDER_NAME_PATTERN = re.compile(rf"{re.escape(WORK_FOLDER_PREFIX)}[a-z0-9_]{{8}}")
# A work folder is opened for its lock alone: as a real folder, never through a link, and never inherited by the
# programs the transcription runs (ffmpeg, whisper-cli), so none of them keeps the lock once the run has ended.
WORK_FOLDER_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
# The search for leftovers lists the meeting folder.
MEETING_FOLDER_LISTING_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# A run's own descriptor of its meeting folder only names entries in it, which needs no permission to read it.
MEETING_FOLDER_PATH_FLAGS = os.O_PATH | os.O_DIRECTORY | os.O_CLOEXEC
# Never wait for a lock: one that is held is a live run's, or another run's that is removing a leftover.
WORK_FOLDER_LOCK_OPERATION = fcntl.LOCK_EX | fcntl.LOCK_NB
# How many new work folders a run makes, each one taken by another run for a leftover, before it gives up.
WORK_FOLDER_ATTEMPTS = 3
WORK_FOLDERS_TAKEN_MESSAGE = "another transcription removed each new work folder before it could be locked"
# The log lines give the reason only: an error's own text names the meeting folder.
LEFTOVERS_NOT_LISTED_LOG_FORMAT = "cannot look for work folders that killed transcriptions left: %s"
LEFTOVER_NOT_REMOVED_LOG_FORMAT = "cannot check or remove a work folder that a killed transcription may have left: %s"
LEFTOVERS_REMOVED_LOG_FORMAT = "removed %d work folder(s) that killed transcriptions left"
OWN_FOLDER_NOT_LOCKED_LOG_FORMAT = "cannot lock the transcription's work folder, so it goes on without the lock: %s"
OWN_FOLDER_DELETED_LOG_MESSAGE = "the transcription's work folder was deleted before the transcription ended"


class _WorkFolderTakenError(Exception):
    """Raised when another run took a new work folder for a leftover before its lock: it removed it, or is about to."""


@contextmanager
def hold_work_folder(meeting_folder: Path) -> Iterator[Path]:
    """Remove the work folders that killed transcriptions left, then make this run's and hold its lock for the block.

    The folder is removed when the block ends, however it ends, wherever its meeting folder is by then. A run killed
    before that leaves it to the next transcription in the same meeting folder, or to the next catch-up.

    Parameters
    ----------
    meeting_folder
        The recording's folder, which holds the work folders.

    Yields
    ------
    Path
        This run's work folder, owner-only (``tempfile.mkdtemp``).

    Raises
    ------
    OSError
        If the meeting folder cannot be opened, the work folder cannot be made, or another transcription removed each
        new one before it was locked.
    """
    remove_leftover_work_folders(meeting_folder)
    # Undone in reverse: the work folder is removed, then its lock let go (so no run looking for leftovers takes it
    # while it is being removed), then the meeting folder's descriptor closed.
    with ExitStack() as undo_on_exit:
        meeting_folder_descriptor = os.open(meeting_folder, MEETING_FOLDER_PATH_FLAGS)
        undo_on_exit.callback(os.close, meeting_folder_descriptor)
        work_folder_name, lock_descriptor = _make_locked_work_folder(meeting_folder, meeting_folder_descriptor)
        if lock_descriptor is not None:
            undo_on_exit.callback(os.close, lock_descriptor)
        undo_on_exit.callback(_remove_own_work_folder, meeting_folder_descriptor, work_folder_name)
        yield meeting_folder / work_folder_name


def remove_leftover_work_folders(meeting_folder: Path) -> None:
    """Remove the work folders that killed transcriptions left in a meeting folder, and log how many went.

    Only the meeting folder's own entries are looked at, and of those only real folders, owned by this user, whose
    name is one ``tempfile.mkdtemp`` makes from the prefix and whose lock no live run holds. A link is never followed,
    and anything else is left alone. A failure is logged, never raised: a leftover must never cost the transcript.

    Parameters
    ----------
    meeting_folder
        The recording's folder.
    """
    try:
        removed_count = _remove_leftovers(meeting_folder)
    except OSError as err:
        LOGGER.warning(LEFTOVERS_NOT_LISTED_LOG_FORMAT, _reason_of(err))
        return
    except Exception:  # noqa: BLE001  (fault isolation: a leftover must never cost the transcript)
        LOGGER.exception("the search for work folders that killed transcriptions left failed unexpectedly")
        return
    if removed_count:
        LOGGER.info(LEFTOVERS_REMOVED_LOG_FORMAT, removed_count)


def _remove_leftovers(meeting_folder: Path) -> int:
    """Remove the leftover work folders of a meeting folder and return how many went; log each one that cannot go.

    The meeting folder is read through one descriptor, so every entry is looked at, locked and removed in that one
    folder, even if it is renamed meanwhile.

    Raises
    ------
    OSError
        If the meeting folder cannot be opened or listed.
    """
    meeting_folder_descriptor = os.open(meeting_folder, MEETING_FOLDER_LISTING_FLAGS)
    try:
        entry_names = os.listdir(meeting_folder_descriptor)
        work_folder_names = [name for name in entry_names if WORK_FOLDER_NAME_PATTERN.fullmatch(name)]
        removed_count = 0
        for name in work_folder_names:
            try:
                is_removed = _remove_if_left_over(meeting_folder_descriptor, name)
            except OSError as err:
                LOGGER.warning(LEFTOVER_NOT_REMOVED_LOG_FORMAT, _reason_of(err))
                continue
            if is_removed:
                removed_count += 1
        return removed_count
    finally:
        os.close(meeting_folder_descriptor)


def _remove_if_left_over(meeting_folder_descriptor: int, name: str) -> bool:
    """Remove one entry named like a work folder if a killed run left it, and return whether it was removed.

    A leftover is a real folder, owned by this user, whose lock can be taken. It is removed while that lock is held,
    once its name is checked to be still the locked folder's; ``shutil.rmtree`` works through descriptors on Linux,
    so it never follows a link inside the folder.

    Raises
    ------
    OSError
        If the entry cannot be looked at, locked or removed.
    """
    try:
        entry_status = os.stat(name, dir_fd=meeting_folder_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return False  # its run ended and removed it meanwhile
    if not stat.S_ISDIR(entry_status.st_mode):
        return False  # a link or a file: duotape never makes one by this name
    try:
        leftover_descriptor = os.open(name, WORK_FOLDER_OPEN_FLAGS, dir_fd=meeting_folder_descriptor)
    except FileNotFoundError:
        return False
    try:
        if os.fstat(leftover_descriptor).st_uid != os.getuid():
            return False  # another user's: never a work folder of this user's transcriptions
        try:
            fcntl.flock(leftover_descriptor, WORK_FOLDER_LOCK_OPERATION)
        except BlockingIOError:
            return False  # a live run holds it, or another run is removing it
        if not _names_the_locked_folder(meeting_folder_descriptor, name, leftover_descriptor):
            return False
        shutil.rmtree(name, dir_fd=meeting_folder_descriptor)
    finally:
        os.close(leftover_descriptor)
    return True


def _make_locked_work_folder(meeting_folder: Path, meeting_folder_descriptor: int) -> tuple[str, int | None]:
    """Make this run's work folder and lock it, making another while another run takes each new one for a leftover.

    Parameters
    ----------
    meeting_folder
        The recording's folder, where the work folder is made.
    meeting_folder_descriptor
        The same folder, through which the work folder is locked.

    Returns
    -------
    tuple[str, int | None]
        The folder's name, and the descriptor that holds its lock: None when the folder cannot be locked (logged).

    Raises
    ------
    OSError
        If a folder cannot be made, or another run took each of ``WORK_FOLDER_ATTEMPTS`` new ones.
    """
    for _attempt in range(WORK_FOLDER_ATTEMPTS):
        work_folder_name = Path(tempfile.mkdtemp(prefix=WORK_FOLDER_PREFIX, dir=meeting_folder)).name
        try:
            lock_descriptor = _lock_new_work_folder(meeting_folder_descriptor, work_folder_name)
        except _WorkFolderTakenError:
            continue
        return work_folder_name, lock_descriptor
    raise FileNotFoundError(errno.ENOENT, WORK_FOLDERS_TAKEN_MESSAGE)


def _lock_new_work_folder(meeting_folder_descriptor: int, name: str) -> int | None:
    """Lock a new work folder, and return the descriptor that holds the lock, or None when it cannot be locked (logged).

    Raises
    ------
    _WorkFolderTakenError
        If another run took the folder for a leftover: it is gone, its lock is held, or its name names another one.
    """
    try:
        lock_descriptor = os.open(name, WORK_FOLDER_OPEN_FLAGS, dir_fd=meeting_folder_descriptor)
    except FileNotFoundError as err:
        raise _WorkFolderTakenError from err
    except OSError as err:
        LOGGER.warning(OWN_FOLDER_NOT_LOCKED_LOG_FORMAT, _reason_of(err))
        return None
    try:
        fcntl.flock(lock_descriptor, WORK_FOLDER_LOCK_OPERATION)
    except BlockingIOError as err:
        os.close(lock_descriptor)
        raise _WorkFolderTakenError from err
    except OSError as err:
        os.close(lock_descriptor)
        LOGGER.warning(OWN_FOLDER_NOT_LOCKED_LOG_FORMAT, _reason_of(err))
        return None
    # Another run may have locked and removed the folder before this lock, and let it go since.
    if not _names_the_locked_folder(meeting_folder_descriptor, name, lock_descriptor):
        os.close(lock_descriptor)
        raise _WorkFolderTakenError
    return lock_descriptor


def _names_the_locked_folder(meeting_folder_descriptor: int, name: str, locked_descriptor: int) -> bool:
    """Return whether a name in the meeting folder still names the folder a descriptor is open on.

    Parameters
    ----------
    meeting_folder_descriptor
        The meeting folder, which holds the name.
    name
        The work folder's name.
    locked_descriptor
        The descriptor that holds the work folder's lock.

    Returns
    -------
    bool
        False also when nothing has that name.
    """
    try:
        named_status = os.stat(name, dir_fd=meeting_folder_descriptor, follow_symlinks=False)
    except FileNotFoundError:
        return False
    return os.path.samestat(named_status, os.fstat(locked_descriptor))


def _remove_own_work_folder(meeting_folder_descriptor: int, name: str) -> None:
    """Remove this run's work folder, wherever its meeting folder is now; one deleted already is no error.

    As with ``tempfile.TemporaryDirectory`` before, the run's own error, if it has one, says what went wrong.

    Parameters
    ----------
    meeting_folder_descriptor
        The meeting folder, which follows it if it was moved.
    name
        The work folder's name.
    """
    try:
        shutil.rmtree(name, dir_fd=meeting_folder_descriptor)
    except FileNotFoundError:
        LOGGER.info(OWN_FOLDER_DELETED_LOG_MESSAGE)


def _reason_of(error: OSError) -> str:
    """Return an error's reason, without the path its own text would name."""
    return error.strerror or type(error).__name__
