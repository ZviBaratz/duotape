"""Which folder a path names: its device, its inode, and the inode's generation number where the filesystem tells it.

ext4 and XFS give a deleted folder's inode number to the next new file or folder at once. Those filesystems, and
Btrfs, also give every new inode a generation number, which tells a new folder from the deleted one that had its
inode number. All three stay the same when the folder is renamed on its drive.

A filesystem that does not tell its generation (tmpfs, FAT, overlayfs, NFS, many FUSE filesystems) leaves the device
and inode alone. overlayfs and NFS over ext4 or XFS give a deleted folder's inode number again at once, as those do.
"""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import struct
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

__all__ = ["FolderIdentity", "read_folder_identity", "read_inode_generation"]

LOGGER = logging.getLogger(__name__)
# A folder is opened only to be looked at: read-only, as a folder, and not inherited by any program duotape runs.
FOLDER_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# FS_IOC_GETVERSION is _IOR('v', 1, long) (linux/fs.h): a read, of the size of a C long. On the machines in
# GENERIC_IOCTL_LAYOUT_MACHINES, ioctl numbers are laid out as asm-generic/ioctl.h says: the direction in the top two
# bits, then the size, the type and the number. The kernel writes the generation as a 32-bit int at the start.
IOC_READ_DIRECTION = 2
IOC_DIRECTION_SHIFT = 30
IOC_SIZE_SHIFT = 16
IOC_TYPE_SHIFT = 8
FS_IOC_GETVERSION_TYPE = ord("v")
FS_IOC_GETVERSION_NUMBER = 1
C_LONG_SIZE = struct.calcsize("@l")
FS_IOC_GETVERSION = (
    (IOC_READ_DIRECTION << IOC_DIRECTION_SHIFT)
    | (C_LONG_SIZE << IOC_SIZE_SHIFT)
    | (FS_IOC_GETVERSION_TYPE << IOC_TYPE_SHIFT)
    | FS_IOC_GETVERSION_NUMBER
)
GENERATION_FORMAT = "@I"
# The machines (``uname -m``) whose ioctl numbers follow asm-generic/ioctl.h. Elsewhere (powerpc, mips, sparc,
# alpha, parisc) the directions are coded otherwise, so the same number is a different request (a write, not this
# read), and it is not sent.
GENERIC_IOCTL_LAYOUT_MACHINES = frozenset({
    "x86_64", "i386", "i486", "i586", "i686", "aarch64", "arm64", "armv6l", "armv7l", "armv8l", "riscv64", "s390x",
    "loongarch64",
})  # fmt: skip
RUNNING_MACHINE = os.uname().machine


@dataclass(frozen=True)
class FolderIdentity:
    """Which folder a path names, as the filesystem tells it.

    Attributes
    ----------
    device
        The device the folder is on.
    inode
        Its inode number, which a folder made after this one is deleted can get.
    generation
        Its inode's generation number, which tells it from an earlier folder with the same inode number; None when
        the filesystem does not tell it (tmpfs, FAT, overlayfs, NFS, many FUSE filesystems).
    """

    device: int
    inode: int
    generation: int | None


def read_inode_generation(
    descriptor: int,
    *,
    ioctl: Callable[[int, int, bytes], bytes] = fcntl.ioctl,
    machine: str = RUNNING_MACHINE,
) -> int | None:
    """Return the inode generation number of an open file or folder, or None when it cannot be told.

    A filesystem that does not tell it refuses the request; that is logged at info level, without the folder's path.

    Parameters
    ----------
    descriptor
        The open file or folder.
    ioctl
        Sends the request (``fcntl.ioctl``); tests pass a stand-in.
    machine
        The machine's architecture (``uname -m``); the request is sent only where its number is known.
    """
    if machine not in GENERIC_IOCTL_LAYOUT_MACHINES:
        return None
    try:
        answer = ioctl(descriptor, FS_IOC_GETVERSION, bytes(C_LONG_SIZE))
    except OSError as err:
        # Only the error's name: its text could name the folder, which holds the meeting's title.
        error_name = errno.errorcode.get(err.errno or 0, str(err.errno))
        LOGGER.info("the folder's filesystem tells no inode generation (%s)", error_name)
        return None
    (generation,) = struct.unpack_from(GENERATION_FORMAT, answer)
    return generation


def read_folder_identity(
    folder: Path, *, read_generation: Callable[[int], int | None] = read_inode_generation
) -> FolderIdentity:
    """Return which folder a path names, all read from one open descriptor, so all three belong to one folder.

    Parameters
    ----------
    folder
        The folder; a link to one is followed.
    read_generation
        Reads the inode generation number of an open descriptor; tests pass a stand-in.

    Returns
    -------
    FolderIdentity
        The folder's device, inode and generation number.

    Raises
    ------
    OSError
        If the folder cannot be opened (it is gone, not a folder, or not readable) or looked at.
    """
    folder_descriptor = os.open(folder, FOLDER_OPEN_FLAGS)
    try:
        folder_status = os.fstat(folder_descriptor)
        generation = read_generation(folder_descriptor)
    finally:
        os.close(folder_descriptor)
    return FolderIdentity(folder_status.st_dev, folder_status.st_ino, generation)
