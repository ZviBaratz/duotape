from __future__ import annotations

import subprocess

import pytest

from duotape.tool_versions import (
    MINIMUM_SYSTEMD_VERSION,
    parse_ffmpeg_version,
    parse_systemd_version,
    read_systemd_version,
    too_old_systemd_message,
)

SYSTEMCTL_VERSION_OUTPUT = "systemd 259 (259.9-0ubuntu0.1)\n+PAM +AUDIT +SELINUX +APPARMOR\n"


def test_the_systemd_version_is_read_from_the_first_line() -> None:
    assert parse_systemd_version(SYSTEMCTL_VERSION_OUTPUT) == 259
    assert parse_systemd_version("not systemd at all") is None


def finishes_with(returncode: int, stdout: str):
    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    return run


def fails_with(error: Exception):
    def run(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
        raise error

    return run


def test_systemctl_is_asked_for_its_version() -> None:
    assert read_systemd_version(run=finishes_with(0, SYSTEMCTL_VERSION_OUTPUT)) == 259


@pytest.mark.parametrize(
    "run",
    [
        finishes_with(1, ""),
        fails_with(FileNotFoundError("systemctl")),
        fails_with(subprocess.TimeoutExpired("systemctl", 10)),
    ],
)
def test_an_unreadable_systemd_version_is_none(run) -> None:
    assert read_systemd_version(run=run) is None


@pytest.mark.parametrize(
    ("first_line", "version"),
    [
        ("ffmpeg version 8.0.1-3ubuntu2 Copyright (c) 2000-2025 the FFmpeg developers", (8, 0)),
        ("ffmpeg version 6.1.1-3ubuntu5 Copyright (c) 2000-2023 the FFmpeg developers", (6, 1)),
        ("ffmpeg version n7.1 Copyright (c) 2000-2024 the FFmpeg developers", (7, 1)),
        # A build from FFmpeg's git tree names no release.
        ("ffmpeg version N-118896-g1234abcd Copyright (c) 2000-2025 the FFmpeg developers", None),
    ],
)
def test_the_ffmpeg_version_is_read_from_its_banner(first_line: str, version: tuple[int, int] | None) -> None:
    assert parse_ffmpeg_version(first_line + "\nbuilt with gcc 15\n") == version


def test_the_systemd_message_names_the_minimum_and_the_installed_version() -> None:
    message = too_old_systemd_message(252)
    assert f"systemd {MINIMUM_SYSTEMD_VERSION} or later" in message
    assert "252" in message
    assert f"systemd {MINIMUM_SYSTEMD_VERSION} or later" in too_old_systemd_message(None)
