"""The versions of systemd and ffmpeg, read from the tools themselves."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable

# Every unit is started with systemd-run --expand-environment=no, which systemd 254 added.
MINIMUM_SYSTEMD_VERSION = 254
# The oldest ffmpeg duotape is documented for. No option it uses is known to be missing from 6.x, which is untested.
MINIMUM_FFMPEG_VERSION = (7, 0)
# ffmpeg's fd: protocol, which reads and writes a meeting's files through inherited descriptors, is new in 6.0. The
# recorder's -isync, which keeps the two tracks in step, is older: 5.1.
MINIMUM_FFMPEG_FD_PROTOCOL_VERSION = (6, 0)
VERSION_COMMAND_TIMEOUT_S = 10
SYSTEMCTL_VERSION_COMMAND = ("systemctl", "--version")
FFMPEG_VERSION_COMMAND = ("ffmpeg", "-version")
# "systemd 259 (259.9-0ubuntu0.1)"
SYSTEMD_VERSION_PATTERN = re.compile(r"^systemd (\d+)\b")
# "ffmpeg version 8.0.1-3ubuntu2 Copyright …" or "ffmpeg version n7.1 …"; a build from FFmpeg's git tree
# ("N-118896-g…") names no release.
FFMPEG_VERSION_PATTERN = re.compile(r"^ffmpeg version n?(\d+)\.(\d+)")

FfmpegVersion = tuple[int, int]
CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


def parse_systemd_version(systemctl_output: str) -> int | None:
    """Return the version on the first line of ``systemctl --version``, or None when it names none."""
    version_match = SYSTEMD_VERSION_PATTERN.match(systemctl_output)
    return int(version_match.group(1)) if version_match else None


def parse_ffmpeg_version(ffmpeg_output: str) -> FfmpegVersion | None:
    """Return the major and minor version on the first line of ``ffmpeg -version``, or None when it names none."""
    version_match = FFMPEG_VERSION_PATTERN.match(ffmpeg_output)
    if version_match is None:
        return None
    return int(version_match.group(1)), int(version_match.group(2))


def _read_version_output(command: tuple[str, ...], run: CommandRunner) -> str | None:
    """Return a version command's output, or None when it cannot be run or fails."""
    try:
        completed = run(list(command), capture_output=True, text=True, timeout=VERSION_COMMAND_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return completed.stdout if completed.returncode == 0 else None


def read_systemd_version(run: CommandRunner = subprocess.run) -> int | None:
    """Return the installed systemd's version, or None when ``systemctl --version`` gives none."""
    output = _read_version_output(SYSTEMCTL_VERSION_COMMAND, run)
    return parse_systemd_version(output) if output is not None else None


def read_ffmpeg_version(run: CommandRunner = subprocess.run) -> FfmpegVersion | None:
    """Return the installed ffmpeg's major and minor version, or None when ``ffmpeg -version`` gives none."""
    output = _read_version_output(FFMPEG_VERSION_COMMAND, run)
    return parse_ffmpeg_version(output) if output is not None else None


def too_old_systemd_message(installed_version: int | None) -> str:
    """Say that duotape needs a newer systemd, naming the installed version when it is known."""
    requirement = f"duotape needs systemd {MINIMUM_SYSTEMD_VERSION} or later"
    if installed_version is None:
        return requirement
    return f"{requirement}; this system has {installed_version}"
