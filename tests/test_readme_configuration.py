"""The README's configuration table names only keys that the config accepts, so a renamed key cannot linger there."""

from __future__ import annotations

import re
from pathlib import Path

from duotape.config import OPTIONS_BY_SECTION, TRANSCRIBER_EXTRA_KEYS

README = Path(__file__).resolve().parent.parent / "README.md"
CONFIGURATION_HEADING = "## Configuration"
NEXT_SECTION_PREFIX = "## "
# A row's first cell: `[section] key`, more keys of that section as `, `key``, or a table such as
# `[transcription.models]`.
FIRST_CELL_PATTERN = re.compile(r"^\| (?P<cell>`\[[^|]+?) \|")
SECTION_KEY_PATTERN = re.compile(r"^`\[(?P<section>[a-z_.]+)\](?: (?P<key>[a-z_]+))?`$")
MORE_KEY_PATTERN = re.compile(r"^`(?P<key>[a-z_]+)`$")
SUBTABLE_SEPARATOR = "."


def accepted_keys() -> set[tuple[str, str]]:
    keys = {(section, key) for section, options in OPTIONS_BY_SECTION.items() for key in options}
    keys |= {("transcription", key) for key in TRANSCRIBER_EXTRA_KEYS}
    return keys


def configuration_table_cells() -> list[str]:
    readme_text = README.read_text(encoding="utf-8")
    section_text = readme_text.split(CONFIGURATION_HEADING, 1)[1].split(f"\n{NEXT_SECTION_PREFIX}", 1)[0]
    return [match.group("cell") for line in section_text.splitlines() if (match := FIRST_CELL_PATTERN.match(line))]


def named_keys(cell: str) -> list[tuple[str, str]]:
    """Return the (section, key) pairs a first cell names; ``[transcription.models]`` is the key ``models``."""
    first_name, *more_names = cell.split(", ")
    first = SECTION_KEY_PATTERN.match(first_name)
    assert first is not None, f"cannot read the configuration row {cell!r}"
    section = first.group("section")
    if first.group("key") is None:
        parent_section, _, subtable = section.partition(SUBTABLE_SEPARATOR)
        keys = [(parent_section, subtable)]
    else:
        keys = [(section, first.group("key"))]
    for more_name in more_names:
        more = MORE_KEY_PATTERN.match(more_name)
        assert more is not None, f"cannot read the configuration row {cell!r}"
        keys.append((section, more.group("key")))
    return keys


def test_the_table_has_rows() -> None:
    assert len(configuration_table_cells()) >= 10


def test_every_key_in_the_table_is_accepted() -> None:
    accepted = accepted_keys()
    for cell in configuration_table_cells():
        for section, key in named_keys(cell):
            assert (section, key) in accepted, f"the README documents [{section}] {key}, which the config rejects"
