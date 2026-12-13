"""Filesystem helpers that keep duotape's files private and its writes atomic."""

from __future__ import annotations

import errno
import os
import shutil
import stat
import tempfile
import time
from pathlib import Path

PRIVATE_FILE_MODE = 0o600
PRIVATE_DIR_MODE = 0o700
# The umask under which every new file and folder is owner-only.
PRIVATE_UMASK = 0o077
# The permission bits that let anyone but the owner read, write or enter a file or folder.
GROUP_AND_OTHER_BITS = 0o077
# What chmod fails with on a filesystem without Unix permissions: FAT and exFAT refuse it, some FUSE ones lack it.
CHMOD_UNSUPPORTED_ERRNOS = frozenset({errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP})
BACKUP_TIMESTAMP_FORMAT = "%Y%m%d-%H%M%S"
BACKUP_SUFFIX = ".bak"


def atomic_write_text(path: Path, text: str, mode: int = PRIVATE_FILE_MODE) -> None:
    """Write a text file so readers never see it half-written.

    The text goes to a temporary file in the same directory, which then replaces the target in one rename.

    Parameters
    ----------
    path
        The file to write.
    text
        Its new content, written as UTF-8.
    mode
        The permission bits of the written file (owner-only by default).

    Raises
    ------
    OSError
        If the directory is not writable or the disk is full. On any failure, a Ctrl-C included, the temporary file
        is removed before the exception goes on.
    """
    file_descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(file_descriptor, "w", encoding="utf-8") as temporary_file:
            temporary_file.write(text)
        set_mode_where_supported(temporary_path, mode)
        os.replace(temporary_path, path)
    except BaseException:
        # Any failure, a Ctrl-C included, must not leave the hidden temporary file behind.
        temporary_path.unlink(missing_ok=True)
        raise


def replace_file_keeping_a_backup(path: Path, text: str) -> bool:
    """Write a text file unless it already holds exactly this text, copying a file it changes aside first.

    The copy is named ``<name>.<YYYYmmdd-HHMMSS>.bak``, next to the file, and is owner-only like the new file. An
    unchanged file is left alone, so running the same setup twice leaves no copies behind.

    Parameters
    ----------
    path
        The file to write.
    text
        Its new content, written as UTF-8 and atomically.

    Returns
    -------
    bool
        Whether the file was written.

    Raises
    ------
    OSError
        If the file cannot be read, copied or written.
    """
    new_content = text.encode("utf-8")
    try:
        current_content: bytes | None = path.read_bytes()
    except FileNotFoundError:
        current_content = None
    if current_content == new_content:
        return False
    if current_content is not None:
        backup_timestamp = time.strftime(BACKUP_TIMESTAMP_FORMAT)
        backup_path = path.with_name(f"{path.name}.{backup_timestamp}{BACKUP_SUFFIX}")
        # Not copy2: it would copy the original's mode, and OBS saves its files group-readable.
        shutil.copyfile(path, backup_path)
        os.chmod(backup_path, PRIVATE_FILE_MODE)
    atomic_write_text(path, text)
    return True


def is_owned_by_current_user(path: Path) -> bool:
    """Return whether this process's user owns ``path``.

    Raises
    ------
    OSError
        If the path cannot be examined, for example because it does not exist.
    """
    return path.stat().st_uid == os.getuid()


def set_mode_where_supported(path: Path, mode: int) -> None:
    """Set the permission bits of a file or folder of one's own, unless its filesystem has none to set.

    A FAT or exFAT drive refuses chmod, and keeps the permissions it was mounted with; that is not an error here.
    Callers that need the result check it with ``is_private``.

    Raises
    ------
    OSError
        If chmod fails for any other reason: the path belongs to another user (which chmod also reports as EPERM),
        it is missing, or an I/O error.
    """
    try:
        os.chmod(path, mode)
    except OSError as err:
        if err.errno not in CHMOD_UNSUPPORTED_ERRNOS or not is_owned_by_current_user(path):
            raise


def is_private(path: Path) -> bool:
    """Return whether ``path`` is this process's user's, and only they may read, write or enter it.

    Raises
    ------
    OSError
        If the path cannot be examined, for example because it does not exist.
    """
    path_status = path.stat()
    is_owner_only = stat.S_IMODE(path_status.st_mode) & GROUP_AND_OTHER_BITS == 0
    return path_status.st_uid == os.getuid() and is_owner_only


def ensure_private_dir(path: Path) -> Path:
    """Create a directory (and its parents) if needed and make it accessible to its owner only.

    Parameters
    ----------
    path
        The directory.

    Returns
    -------
    Path
        The same path, for chaining.
    """
    path.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    os.chmod(path, PRIVATE_DIR_MODE)
    return path
