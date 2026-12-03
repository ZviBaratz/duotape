"""Hand ffmpeg and ffprobe a meeting's file through an inherited file descriptor, so no argument names it.

Every local user can read a process's arguments (/proc/PID/cmdline), and a meeting's file names hold its title. The
file a process has open is its owner's alone. ffmpeg's ``fd:`` protocol reads or writes a descriptor the process
inherited, and can seek in it, which Matroska needs to write its index and duration at the end.
"""

from __future__ import annotations

import os
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path

from duotape.fs_utils import PRIVATE_FILE_MODE

FD_PROTOCOL_OPTION = "-fd"
FD_PROTOCOL_URL = "fd:"


FFMPEG_INPUT_OPTION = "-i"


def descriptor_url_arguments(descriptor: int) -> list[str]:
    """Return the arguments that name an inherited descriptor as ffprobe's input, or as ffmpeg's output."""
    return [FD_PROTOCOL_OPTION, str(descriptor), FD_PROTOCOL_URL]


def descriptor_input_arguments(descriptor: int) -> list[str]:
    """Return the arguments that give ffmpeg an inherited descriptor as its input."""
    return [FD_PROTOCOL_OPTION, str(descriptor), FFMPEG_INPUT_OPTION, FD_PROTOCOL_URL]


@contextmanager
def open_for_reading(path: Path | str, *, dir_fd: int | None = None) -> Generator[int]:
    """Open a file for a child process to read through ``fd:``; the parent's descriptor is closed afterwards.

    Parameters
    ----------
    path
        The file; relative to ``dir_fd`` when that is given.
    dir_fd
        An open folder that a relative ``path`` is found in, which still finds it after the folder is renamed.

    Raises
    ------
    OSError
        If the file cannot be opened.
    """
    descriptor = os.open(path, os.O_RDONLY | os.O_CLOEXEC, dir_fd=dir_fd)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def create_for_writing(path: Path | str, *, dir_fd: int | None = None) -> Generator[int]:
    """Create (or empty) an owner-only file for a child process to write through ``fd:``; closed afterwards.

    Parameters
    ----------
    path
        The file; relative to ``dir_fd`` when that is given.
    dir_fd
        An open folder that a relative ``path`` is created in, which stays the same folder if it is renamed.

    Raises
    ------
    OSError
        If the file cannot be created.
    """
    create_flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_CLOEXEC
    descriptor = os.open(path, create_flags, PRIVATE_FILE_MODE, dir_fd=dir_fd)
    try:
        yield descriptor
    finally:
        os.close(descriptor)
