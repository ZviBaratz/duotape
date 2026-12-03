#!/usr/bin/env python3
"""Print one version's section of CHANGELOG.md, for the GitHub release's notes.

The changelog follows Keep a Changelog: each release is a ``## [<version>] - <date>`` heading, and link definitions
such as ``[0.1.0]: https://…`` close the file. A missing or empty section is an error, so the release workflow stops
before anything is published.

Usage: ``release_notes.py CHANGELOG.md 0.1.0``
"""

from __future__ import annotations

import argparse
import re
import sys
from collections.abc import Sequence
from pathlib import Path

SECTION_HEADING_PATTERN = re.compile(r"^## \[(?P<version>[^\]]+)\]")
NEXT_SECTION_PREFIX = "## "
LINK_DEFINITION_PATTERN = re.compile(r"^\[[^\]]+\]: \S")
CHANGELOG_NAME = "CHANGELOG.md"
# Keep a Changelog's section for what is not released yet; never a release's notes.
UNRELEASED_SECTION_NAME = "unreleased"


class ReleaseNotesError(Exception):
    """Raised when the changelog has no usable section for the version."""


def _section_starts(lines: Sequence[str], version: str) -> list[int]:
    """Return the indexes of the headings of ``version``'s sections; none for the unreleased section."""
    starts: list[int] = []
    if version.lower() == UNRELEASED_SECTION_NAME:
        return starts
    for index, line in enumerate(lines):
        heading = SECTION_HEADING_PATTERN.match(line)
        if heading is not None and heading.group("version") == version:
            starts.append(index)
    return starts


def _section_body(lines: Sequence[str], heading_index: int) -> list[str]:
    """Return the lines after a heading, up to the next section or the closing link definitions."""
    body = []
    for line in lines[heading_index + 1 :]:
        if line.startswith(NEXT_SECTION_PREFIX) or LINK_DEFINITION_PATTERN.match(line):
            break
        body.append(line)
    return body


def extract_release_notes(changelog_text: str, version: str) -> str:
    """Return the body of ``version``'s section, without its heading and surrounding blank lines.

    Parameters
    ----------
    changelog_text
        The whole changelog.
    version
        The version as its heading writes it, e.g. ``0.2.0rc1``. It is matched whole, so ``0.2.0`` never finds
        ``0.2.0rc1``'s section.

    Returns
    -------
    str
        The section's text, ending in one newline.

    Raises
    ------
    ReleaseNotesError
        If the version has no section, more than one, or an empty one.
    """
    lines = changelog_text.splitlines()
    starts = _section_starts(lines, version)
    if not starts:
        raise ReleaseNotesError(f"no {CHANGELOG_NAME} section for {version}")
    if len(starts) > 1:
        raise ReleaseNotesError(f"two {CHANGELOG_NAME} sections for {version}")
    notes = "\n".join(_section_body(lines, starts[0])).strip("\n")
    if not notes.strip():
        raise ReleaseNotesError(f"the {CHANGELOG_NAME} section for {version} is empty")
    return notes + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    """Print the notes for the version given on the command line; return the exit status."""
    parser = argparse.ArgumentParser(description="Print one version's section of the changelog.")
    parser.add_argument("changelog", type=Path, help="the changelog, e.g. CHANGELOG.md")
    parser.add_argument("version", help="the version whose section to print, e.g. 0.1.0")
    arguments = parser.parse_args(argv)
    try:
        changelog_text = arguments.changelog.read_text(encoding="utf-8")
    except OSError as err:
        print(f"error: cannot read {arguments.changelog}: {err.strerror}", file=sys.stderr)
        return 1
    try:
        notes = extract_release_notes(changelog_text, arguments.version)
    except ReleaseNotesError as err:
        print(f"error: {err}", file=sys.stderr)
        return 1
    sys.stdout.write(notes)
    return 0


if __name__ == "__main__":
    sys.exit(main())
