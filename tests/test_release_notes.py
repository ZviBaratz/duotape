"""The release notes: one version's section of CHANGELOG.md, which the release workflow gives GitHub."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from packaging_scripts import PACKAGING_DIR, load_packaging_script

release_notes = load_packaging_script("release_notes.py", "duotape_release_notes")
SCRIPT = PACKAGING_DIR / "release_notes.py"

CHANGELOG = """# Changelog

All notable changes to this project are documented in this file.

## [Unreleased]

### Fixed

- Something not yet released.

## [0.2.0rc1] - 2026-12-10

### Added

- A pre-release feature.

## [0.1.0] - 2026-12-01

### Added

- The first release.

  With a second paragraph.

[unreleased]: https://github.com/ZviBaratz/duotape/compare/v0.2.0rc1...HEAD
[0.2.0rc1]: https://github.com/ZviBaratz/duotape/compare/v0.1.0...v0.2.0rc1
[0.1.0]: https://github.com/ZviBaratz/duotape/releases/tag/v0.1.0
"""


def test_the_notes_are_the_section_of_that_version() -> None:
    notes = release_notes.extract_release_notes(CHANGELOG, "0.2.0rc1")
    assert notes == "### Added\n\n- A pre-release feature.\n"


def test_the_last_section_ends_before_the_link_definitions() -> None:
    notes = release_notes.extract_release_notes(CHANGELOG, "0.1.0")
    assert notes == "### Added\n\n- The first release.\n\n  With a second paragraph.\n"


def test_a_version_is_matched_whole() -> None:
    # 0.2.0 is not 0.2.0rc1, so its release cannot borrow the pre-release's notes.
    with pytest.raises(release_notes.ReleaseNotesError, match=r"no CHANGELOG\.md section for 0\.2\.0$"):
        release_notes.extract_release_notes(CHANGELOG, "0.2.0")


def test_the_unreleased_section_is_never_a_version() -> None:
    with pytest.raises(release_notes.ReleaseNotesError, match="no CHANGELOG.md section"):
        release_notes.extract_release_notes(CHANGELOG, "Unreleased")


def test_an_empty_section_is_an_error() -> None:
    changelog = "# Changelog\n\n## [0.3.0] - 2026-12-20\n\n## [0.2.0] - 2026-12-15\n\n- Something.\n"
    with pytest.raises(release_notes.ReleaseNotesError, match=r"the CHANGELOG\.md section for 0\.3\.0 is empty"):
        release_notes.extract_release_notes(changelog, "0.3.0")


def test_a_version_with_two_sections_is_an_error() -> None:
    changelog = "## [0.3.0] - 2026-12-20\n\n- One.\n\n## [0.3.0] - 2026-12-21\n\n- Two.\n"
    with pytest.raises(release_notes.ReleaseNotesError, match=r"two CHANGELOG\.md sections for 0\.3\.0"):
        release_notes.extract_release_notes(changelog, "0.3.0")


def run_script(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-I", str(SCRIPT), *arguments], capture_output=True, text=True, check=False, timeout=30
    )


def test_the_script_prints_the_notes(tmp_path: Path) -> None:
    changelog_path = tmp_path / "CHANGELOG.md"
    changelog_path.write_text(CHANGELOG, encoding="utf-8")
    completed = run_script(str(changelog_path), "0.2.0rc1")
    assert (completed.returncode, completed.stdout, completed.stderr) == (
        0,
        "### Added\n\n- A pre-release feature.\n",
        "",
    )


def test_the_script_reports_a_missing_section_without_a_traceback(tmp_path: Path) -> None:
    changelog_path = tmp_path / "CHANGELOG.md"
    changelog_path.write_text(CHANGELOG, encoding="utf-8")
    completed = run_script(str(changelog_path), "9.9.9")
    assert completed.returncode == 1
    assert completed.stdout == ""
    assert completed.stderr == "error: no CHANGELOG.md section for 9.9.9\n"


def test_the_script_reports_a_missing_changelog(tmp_path: Path) -> None:
    completed = run_script(str(tmp_path / "CHANGELOG.md"), "0.1.0")
    assert completed.returncode == 1
    assert completed.stderr.startswith(f"error: cannot read {tmp_path / 'CHANGELOG.md'}: ")
    assert "Traceback" not in completed.stderr
