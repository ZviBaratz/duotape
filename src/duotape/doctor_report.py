"""The lines of ``duotape doctor``'s report: their levels, and their colour on a terminal."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import TextIO

# The colour of each level's label, as an ANSI SGR code.
LEVEL_COLOUR_CODES = {"ok": "32", "warn": "33", "fail": "31"}
LEVEL_LABEL_WIDTH = 4
ANSI_RESET = "\033[0m"
# https://no-color.org: any non-empty value turns colour off.
NO_COLOR_VARIABLE = "NO_COLOR"


class CheckLevel(StrEnum):
    """How serious a check's result is."""

    OK = "ok"
    WARN = "warn"
    FAIL = "fail"


@dataclass(frozen=True)
class DoctorCheck:
    """One line of the report."""

    level: CheckLevel
    message: str


def feature_shortcoming(label: str, reason: str, *, off_note_template: str | None) -> DoctorCheck:
    """Report what a feature lacks: a warning, or, when the user turned the feature off, an OK line keeping the reason.

    Parameters
    ----------
    label
        What the line is about, such as ``"video"``; the line starts with it and a colon.
    reason
        What the feature lacks.
    off_note_template
        How the OK line says that the feature is off, with a ``{reason}`` field; None while the feature is on.

    Returns
    -------
    DoctorCheck
        An OK line when the feature is off, else a WARN line.
    """
    if off_note_template is None:
        return DoctorCheck(CheckLevel.WARN, f"{label}: {reason}")
    off_note = off_note_template.format(reason=reason)
    return DoctorCheck(CheckLevel.OK, f"{label}: {off_note}")


def should_use_colour(stream: TextIO, environment: Mapping[str, str]) -> bool:
    """Return whether the report may be coloured: on a terminal, unless ``NO_COLOR`` is set to anything."""
    if environment.get(NO_COLOR_VARIABLE):
        return False
    return stream.isatty()


def format_check_line(check: DoctorCheck, *, use_colour: bool) -> str:
    """Return a report line: the level's label, padded to one width, then the message."""
    label = check.level.upper()
    padding = " " * (LEVEL_LABEL_WIDTH - len(label))
    if use_colour:
        label = f"\033[{LEVEL_COLOUR_CODES[check.level]}m{label}{ANSI_RESET}"
    return f"  {label}{padding} {check.message}"


def format_summary_line(checks: Sequence[DoctorCheck]) -> str:
    """Return the report's last line, which counts the checks at each level.

    Parameters
    ----------
    checks
        Every line of the report, the config line included.

    Returns
    -------
    str
        Such as ``Summary: 12 ok, 1 warning, 0 failed``.
    """
    ok_count = sum(check.level is CheckLevel.OK for check in checks)
    warning_count = sum(check.level is CheckLevel.WARN for check in checks)
    failed_count = sum(check.level is CheckLevel.FAIL for check in checks)
    warning_word = "warning" if warning_count == 1 else "warnings"
    return f"Summary: {ok_count} ok, {warning_count} {warning_word}, {failed_count} failed"
