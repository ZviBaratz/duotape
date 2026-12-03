from __future__ import annotations

import subprocess

import pytest

from duotape.wireplumber import (
    keeps_the_far_side_across_the_switch,
    parse_autoswitch_setting,
    parse_wireplumber_version,
    read_autoswitch_setting,
    read_wireplumber_version,
)

# What `wireplumber --version` printed on Ubuntu 26.04 (2026-11-25).
VERSION_OUTPUT = "wireplumber\nCompiled with libwireplumber 0.5.13\nLinked with libwireplumber 0.5.13\n"


def test_the_version_is_read_from_the_linked_library() -> None:
    assert parse_wireplumber_version(VERSION_OUTPUT) == (0, 5, 13)


def test_the_linked_library_wins_over_the_one_it_was_compiled_with() -> None:
    output = "wireplumber\nCompiled with libwireplumber 0.5.12\nLinked with libwireplumber 0.5.14\n"
    assert parse_wireplumber_version(output) == (0, 5, 14)


def test_unreadable_version_output_is_no_version() -> None:
    assert parse_wireplumber_version("wireplumber, a session manager\n") is None


@pytest.mark.parametrize(("output", "is_on"), [("Value: true\n", True), ("Value: false\n", False), ("", None)])
def test_the_autoswitch_setting_is_read(output: str, is_on: bool | None) -> None:
    assert parse_autoswitch_setting(output) is is_on


@pytest.mark.parametrize(
    ("version", "keeps_it"), [((0, 5, 12), False), ((0, 5, 13), True), ((0, 6, 0), True), ((0, 4, 17), False)]
)
def test_the_far_side_survives_the_switch_from_0_5_13(version: tuple[int, int, int], keeps_it: bool) -> None:
    # WirePlumber 0.5.13 added the headset speaker node that exists in both modes ("support for loopback sink nodes").
    assert keeps_the_far_side_across_the_switch(version) is keeps_it


def fails_with(error: Exception):
    def run(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
        raise error

    return run


def exits_with(returncode: int, stdout: str):
    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    return run


@pytest.mark.parametrize(
    "run",
    [
        fails_with(FileNotFoundError("wireplumber")),
        fails_with(subprocess.TimeoutExpired("wireplumber", 5)),
        fails_with(PermissionError("wireplumber")),
        exits_with(1, VERSION_OUTPUT),
    ],
)
def test_a_version_that_cannot_be_read_is_none(run) -> None:
    assert read_wireplumber_version(run=run) is None


def test_the_version_is_read_from_the_command() -> None:
    assert read_wireplumber_version(run=exits_with(0, VERSION_OUTPUT)) == (0, 5, 13)


@pytest.mark.parametrize("run", [fails_with(FileNotFoundError("wpctl")), exits_with(1, "Value: true\n")])
def test_a_setting_that_cannot_be_read_is_none(run) -> None:
    assert read_autoswitch_setting(run=run) is None


def test_the_setting_is_read_from_wpctl() -> None:
    assert read_autoswitch_setting(run=exits_with(0, "Value: false\n")) is False
