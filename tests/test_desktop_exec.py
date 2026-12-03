"""The ``Exec`` of a desktop entry's main group: how it is read."""

from __future__ import annotations

import pytest

from duotape.desktop_exec import main_exec_argv

MAIN_AND_ACTION = (
    "[Desktop Entry]\nName=duotape\nExec=/usr/bin/duotape tray\nActions=audio-only;\n\n"
    "[Desktop Action audio-only]\nName=Audio only\nExec=/usr/bin/duotape start --audio-only\n"
)


def test_the_main_groups_exec_is_split_into_arguments() -> None:
    assert main_exec_argv(MAIN_AND_ACTION) == ["/usr/bin/duotape", "tray"]


def test_an_action_groups_exec_is_not_the_main_exec() -> None:
    text = "[Desktop Entry]\nName=x\n\n[Desktop Action a]\nExec=/usr/bin/duotape toggle\n"
    assert main_exec_argv(text) is None


def test_a_quoted_argument_keeps_its_spaces() -> None:
    text = '[Desktop Entry]\nExec="/opt/my apps/duotape" tray\n'
    assert main_exec_argv(text) == ["/opt/my apps/duotape", "tray"]


def test_the_values_own_escapes_are_undone_before_the_arguments_are_split() -> None:
    # In the file, \s is a space and \\ is one backslash; a quoted argument's own escape then needs two of those.
    text = r"[Desktop Entry]" + "\n" + r'Exec="/opt/my\sapps/du\\\\otape" tray' + "\n"
    assert main_exec_argv(text) == ["/opt/my apps/du\\otape", "tray"]


def test_whitespace_around_the_equals_sign_is_allowed() -> None:
    assert main_exec_argv("[Desktop Entry]\nExec = /usr/bin/duotape tray\n") == ["/usr/bin/duotape", "tray"]


def test_an_entry_without_exec_has_no_argv() -> None:
    assert main_exec_argv("[Desktop Entry]\nName=x\n") is None


@pytest.mark.parametrize("exec_value", ['"unterminated tray', ""])
def test_an_unreadable_exec_has_no_argv(exec_value: str) -> None:
    assert main_exec_argv(f"[Desktop Entry]\nExec={exec_value}\n") is None
