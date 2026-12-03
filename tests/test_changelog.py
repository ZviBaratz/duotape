"""CHANGELOG.md, from which the release workflow takes a release's notes, in the Keep a Changelog format."""

from __future__ import annotations

import re
from pathlib import Path

import duotape
from packaging_scripts import load_packaging_script

release_notes = load_packaging_script("release_notes.py", "duotape_release_notes")

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"
SECTION_HEADING_PATTERN = re.compile(r"^## \[(?P<name>[^\]]+)\](?P<suffix>.*)$")
RELEASE_DATE_SUFFIX_PATTERN = re.compile(r"^ - \d{4}-\d{2}-\d{2}$")
UNRELEASED_SECTION_NAME = "Unreleased"
NEXT_SECTION_PREFIX = "## "


def section_headings() -> list[re.Match[str]]:
    lines = CHANGELOG.read_text(encoding="utf-8").splitlines()
    return [heading for line in lines if (heading := SECTION_HEADING_PATTERN.match(line))]


def unreleased_notes() -> str:
    changelog_text = CHANGELOG.read_text(encoding="utf-8")
    heading = f"{NEXT_SECTION_PREFIX}[{UNRELEASED_SECTION_NAME}]"
    if heading not in changelog_text:
        return ""
    return changelog_text.split(heading, 1)[1].split(f"\n{NEXT_SECTION_PREFIX}", 1)[0].strip()


def test_every_release_has_a_date() -> None:
    for heading in section_headings():
        if heading.group("name") != UNRELEASED_SECTION_NAME:
            assert RELEASE_DATE_SUFFIX_PATTERN.match(heading.group("suffix")), heading.group(0)


def test_the_version_about_to_be_released_has_notes() -> None:
    # A tag of duotape.__version__ takes its section's notes; until the release is dated, they are under Unreleased.
    changelog_text = CHANGELOG.read_text(encoding="utf-8")
    try:
        notes = release_notes.extract_release_notes(changelog_text, duotape.__version__)
    except release_notes.ReleaseNotesError:
        notes = unreleased_notes()
    assert notes.strip()


def test_the_unreleased_section_comes_first() -> None:
    names = [heading.group("name") for heading in section_headings()]
    assert names
    assert UNRELEASED_SECTION_NAME not in names[1:]
