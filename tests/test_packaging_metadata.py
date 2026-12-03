"""The package's metadata in pyproject.toml: what pipx and a distribution package build from."""

from __future__ import annotations

import importlib
import re
import tomllib
from pathlib import Path

import duotape

REPO_DIR = Path(__file__).resolve().parent.parent
PYPROJECT = tomllib.loads((REPO_DIR / "pyproject.toml").read_text(encoding="utf-8"))
PROJECT = PYPROJECT["project"]
VERSION_ASSIGNMENT_PATTERN = re.compile(r'^__version__ = "[^"]+"$', re.MULTILINE)


def test_there_are_no_runtime_dependencies() -> None:
    # CLAUDE.md: no PyPI runtime dependencies; PyGObject comes from the system.
    assert PROJECT["dependencies"] == []
    assert "optional-dependencies" not in PROJECT


def test_the_duotape_command_runs_the_cli() -> None:
    module_name, function_name = PROJECT["scripts"]["duotape"].split(":")
    assert callable(getattr(importlib.import_module(module_name), function_name))
    assert set(PROJECT["scripts"]) == {"duotape"}


def test_the_version_has_one_source() -> None:
    assert "version" not in PROJECT
    assert "version" in PROJECT["dynamic"]
    version_file = REPO_DIR / PYPROJECT["tool"]["hatch"]["version"]["path"]
    assert version_file == Path(duotape.__file__).resolve()
    assert VERSION_ASSIGNMENT_PATTERN.search(version_file.read_text(encoding="utf-8"))


def test_the_license_files_it_names_exist() -> None:
    assert PROJECT["license"] == "Apache-2.0"
    for license_file in PROJECT["license-files"]:
        assert (REPO_DIR / license_file).is_file()


def test_it_names_where_the_project_lives() -> None:
    assert {"Homepage", "Repository", "Issues", "Changelog"} <= set(PROJECT["urls"])
    assert PROJECT["authors"]
    assert "email" not in PROJECT["authors"][0]
