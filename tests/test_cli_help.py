"""The ``--help`` text of ``duotape`` and of each of its commands, compared with the snapshots in ``fixtures/cli_help``.

The snapshots hold the exact text, so a change to the parser that is meant to change nothing (a move to another
module) is proved to change no help text. To change a help text on purpose, write the new text into its snapshot.

argparse writes the same text on every Python CI runs (3.11 to 3.14) once the environment fixes two things, and no
text is rewritten:

- the width: argparse wraps to the terminal's width, which it reads from ``COLUMNS``;
- colour: Python 3.14 colours help when ``FORCE_COLOR`` or ``PYTHON_COLORS=1`` is set (as some CI services do).
  ``NO_COLOR`` turns it off, but ``PYTHON_COLORS=1`` overrides ``NO_COLOR``, so both forcing variables are unset.

Python 3.13 changed how an option with a short and a long form shows its value: ``-o, --output OUTPUT`` where 3.12
wrote ``-o OUTPUT, --output OUTPUT``. No duotape option has both forms and takes a value (``discard``'s ``--yes, -y``
takes none), so no snapshot shows the difference; an option that does would fail here on one side of 3.13.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from duotape.cli import build_parser

HELP_SNAPSHOTS_DIR = Path(__file__).parent / "fixtures" / "cli_help"
HELP_SNAPSHOT_SUFFIX = ".txt"
# The width the snapshots were written at: argparse's default when no terminal can be measured.
HELP_WIDTH_COLUMNS = 80
TOP_LEVEL_PROG = "duotape"
# Variables that make Python 3.14's argparse colour its help even when stdout is not a terminal.
COLOUR_FORCING_VARIABLES = ("FORCE_COLOR", "PYTHON_COLORS")


def command_names() -> list[str]:
    """Return the name of every command the parser registers, the hidden ``_`` ones included, in their order."""
    subcommands_action = next(
        action for action in build_parser()._actions if isinstance(action, argparse._SubParsersAction)
    )
    return list(subcommands_action.choices)


def snapshot_path(command_line: list[str]) -> Path:
    """Return the snapshot of ``duotape <command_line> --help`` (``["stop"]`` -> ``duotape-stop.txt``)."""
    snapshot_name = "-".join([TOP_LEVEL_PROG, *command_line])
    return HELP_SNAPSHOTS_DIR / f"{snapshot_name}{HELP_SNAPSHOT_SUFFIX}"


HELP_COMMAND_LINES = [[], *([command] for command in command_names())]


@pytest.fixture
def plain_fixed_width_help(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make argparse write its help at a fixed width and without colour, on every Python."""
    monkeypatch.setenv("COLUMNS", str(HELP_WIDTH_COLUMNS))
    monkeypatch.setenv("NO_COLOR", "1")
    for variable in COLOUR_FORCING_VARIABLES:
        monkeypatch.delenv(variable, raising=False)


@pytest.mark.usefixtures("plain_fixed_width_help")
@pytest.mark.parametrize("command_line", HELP_COMMAND_LINES, ids=lambda command_line: " ".join(command_line) or "-")
def test_help_text_matches_its_snapshot(command_line: list[str], capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        build_parser().parse_args([*command_line, "--help"])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == snapshot_path(command_line).read_text(encoding="utf-8")


def test_every_snapshot_belongs_to_a_command() -> None:
    # A command removed or renamed must take its snapshot with it, or the snapshot would prove nothing.
    expected_snapshots = {snapshot_path(command_line) for command_line in HELP_COMMAND_LINES}
    assert set(HELP_SNAPSHOTS_DIR.glob(f"*{HELP_SNAPSHOT_SUFFIX}")) == expected_snapshots
