"""Which folder a path names: its device, its inode, and the inode's generation where the filesystem keeps one."""

from __future__ import annotations

import errno
import os
import stat
import struct
from pathlib import Path

import pytest

from duotape.folder_identity import (
    C_LONG_SIZE,
    FS_IOC_GETVERSION,
    FolderIdentity,
    read_folder_identity,
    read_inode_generation,
)

# FS_IOC_GETVERSION as the kernel's headers give it, for a 64-bit and a 32-bit C long.
KERNEL_FS_IOC_GETVERSION_64_BIT = 0x80087601
KERNEL_FS_IOC_GETVERSION_32_BIT = 0x80047601
# An inode generation number as the kernel writes it: a 32-bit int, at the start of a buffer the size of a C long.
GENERATION = 0x9502A114
# A folder descriptor number for the tests that never open one.
FOLDER_DESCRIPTOR = 7


class FakeIoctl:
    """Answers FS_IOC_GETVERSION with ``GENERATION``, or raises ``refusal``; notes each call."""

    def __init__(self, *, refusal: OSError | None = None) -> None:
        self.calls: list[tuple[int, int, bytes]] = []
        self.refusal = refusal

    def __call__(self, descriptor: int, request: int, argument: bytes) -> bytes:
        self.calls.append((descriptor, request, argument))
        if self.refusal is not None:
            raise self.refusal
        # The tail is not zero, so that a decoder reading more than the kernel's int gets a different number.
        return struct.pack("@I", GENERATION).ljust(len(argument), b"\xff")


def test_the_request_is_the_kernels_fs_ioc_getversion() -> None:
    expected_request = KERNEL_FS_IOC_GETVERSION_64_BIT if C_LONG_SIZE == 8 else KERNEL_FS_IOC_GETVERSION_32_BIT
    assert expected_request == FS_IOC_GETVERSION


def test_the_generation_is_read_from_the_int_the_kernel_writes() -> None:
    ioctl = FakeIoctl()
    assert read_inode_generation(FOLDER_DESCRIPTOR, ioctl=ioctl, machine="x86_64") == GENERATION
    assert ioctl.calls == [(FOLDER_DESCRIPTOR, FS_IOC_GETVERSION, bytes(C_LONG_SIZE))]


@pytest.mark.parametrize("refusal_errno", [errno.ENOTTY, errno.EOPNOTSUPP, errno.EINVAL])
def test_a_filesystem_without_generations_gives_none(refusal_errno: int, caplog: pytest.LogCaptureFixture) -> None:
    refusal = OSError(refusal_errno, os.strerror(refusal_errno), "/home/user/Recordings/2026-11-26_1000_board-call")
    ioctl = FakeIoctl(refusal=refusal)
    with caplog.at_level("INFO"):
        assert read_inode_generation(FOLDER_DESCRIPTOR, ioctl=ioctl, machine="x86_64") is None
    assert "board" not in caplog.text


@pytest.mark.parametrize("machine", ["ppc64le", "mips64", "sparc64", "alpha", "parisc64"])
def test_a_machine_whose_ioctl_numbers_differ_is_not_asked(machine: str) -> None:
    # There the same number is a different request: a write, not this read.
    ioctl = FakeIoctl()
    assert read_inode_generation(FOLDER_DESCRIPTOR, ioctl=ioctl, machine=machine) is None
    assert ioctl.calls == []


def test_a_folders_identity_is_its_device_inode_and_generation(tmp_path: Path) -> None:
    folder = tmp_path / "2026-11-26_1000_board-call"
    folder.mkdir()
    asked_descriptors: list[int] = []

    def answer_generation(descriptor: int) -> int:
        asked_descriptors.append(descriptor)
        assert stat.S_ISDIR(os.fstat(descriptor).st_mode)
        return GENERATION

    identity = read_folder_identity(folder, read_generation=answer_generation)
    folder_status = folder.stat()
    assert identity == FolderIdentity(folder_status.st_dev, folder_status.st_ino, GENERATION)
    (asked_descriptor,) = asked_descriptors
    with pytest.raises(OSError, match="Bad file descriptor"):
        os.fstat(asked_descriptor)


def test_the_identity_of_a_missing_folder_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        read_folder_identity(tmp_path / "gone", read_generation=lambda _descriptor: GENERATION)


def test_the_identity_of_a_file_is_an_error(tmp_path: Path) -> None:
    not_a_folder = tmp_path / "meeting.mka"
    not_a_folder.write_bytes(b"flac")
    with pytest.raises(NotADirectoryError):
        read_folder_identity(not_a_folder, read_generation=lambda _descriptor: GENERATION)


def test_a_renamed_folder_keeps_its_identity_on_this_filesystem(tmp_path: Path) -> None:
    folder = tmp_path / "2026-11-26_1000_board-call"
    folder.mkdir()
    identity_before = read_folder_identity(folder)
    assert read_folder_identity(folder.rename(tmp_path / "2026-11-26_1000_budget-review")) == identity_before
