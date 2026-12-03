"""The GNOME shortcut script, run against a fake ``gsettings`` (the real desktop settings are never touched)."""

from __future__ import annotations

import os
import shlex
import subprocess
from pathlib import Path

import pytest

import fake_desktop_tools
from duotape.package_data import GNOME_SHORTCUT_SCRIPT
from fake_desktop_tools import (
    DUOTAPE_KEYBINDING_PATH,
    NO_GNOME_ENV_VAR,
    OTHER_KEYBINDING_PATH,
    STORE_ENV_VAR,
    install_fake_gsettings,
)


@pytest.fixture
def fake_desktop(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_fake_gsettings(bin_dir)
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    return {
        **os.environ,
        "PATH": f"{bin_dir}:{os.environ['PATH']}",
        "HOME": str(tmp_path / "home"),
        "GSETTINGS_BACKEND": "memory",
        STORE_ENV_VAR: str(store_dir),
    }


def make_launcher(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.fixture
def launcher(tmp_path: Path) -> Path:
    return make_launcher(tmp_path / "venv" / "bin" / "duotape")


def store_of(environment: dict[str, str]) -> Path:
    return Path(environment[STORE_ENV_VAR])


def set_custom_list(environment: dict[str, str], value: str) -> None:
    fake_desktop_tools.set_custom_list(store_of(environment), value)


def read_custom_list(environment: dict[str, str]) -> str:
    return fake_desktop_tools.read_custom_list(store_of(environment))


def read_duotape_shortcut_key(environment: dict[str, str], key: str) -> str:
    return fake_desktop_tools.read_duotape_shortcut_key(store_of(environment), key)


def logged_writes(environment: dict[str, str]) -> list[str]:
    return fake_desktop_tools.logged_gsettings_writes(store_of(environment))


def run_shortcut(environment: dict[str, str], *arguments: str) -> subprocess.CompletedProcess[str]:
    # Run through bash, as `duotape gnome-shortcut` does: an installed package need not keep the executable bit.
    return subprocess.run(
        ["bash", str(GNOME_SHORTCUT_SCRIPT), *arguments], env=environment, capture_output=True, text=True, check=False
    )


def test_install_into_an_empty_list_adds_no_empty_entry(fake_desktop: dict[str, str], launcher: Path) -> None:
    # An empty path in this list crashed gsd-media-keys (2026-11-24), killing every shortcut and media key.
    set_custom_list(fake_desktop, "@as []")
    result = run_shortcut(fake_desktop, "install", "--launcher", str(launcher))
    assert result.returncode == 0, result.stderr
    assert read_custom_list(fake_desktop) == repr([DUOTAPE_KEYBINDING_PATH])


def test_install_keeps_existing_shortcuts_and_is_idempotent(fake_desktop: dict[str, str], launcher: Path) -> None:
    set_custom_list(fake_desktop, repr([OTHER_KEYBINDING_PATH]))
    run_shortcut(fake_desktop, "install", "--launcher", str(launcher))
    run_shortcut(fake_desktop, "install", "--launcher", str(launcher))
    assert read_custom_list(fake_desktop) == repr([OTHER_KEYBINDING_PATH, DUOTAPE_KEYBINDING_PATH])


def test_install_runs_the_launcher_it_is_given(fake_desktop: dict[str, str], launcher: Path) -> None:
    set_custom_list(fake_desktop, "@as []")
    run_shortcut(fake_desktop, "install", "--launcher", str(launcher))
    assert read_duotape_shortcut_key(fake_desktop, "command") == f"{launcher} toggle"


def test_a_launcher_path_with_a_space_is_quoted_for_gnome(fake_desktop: dict[str, str], tmp_path: Path) -> None:
    # GNOME splits the command like a shell does, so an unquoted space would split the path in two.
    spaced_launcher = make_launcher(tmp_path / "my apps" / "duotape")
    set_custom_list(fake_desktop, "@as []")
    result = run_shortcut(fake_desktop, "install", "--launcher", str(spaced_launcher))
    assert result.returncode == 0, result.stderr
    command = read_duotape_shortcut_key(fake_desktop, "command")
    assert shlex.split(command) == [str(spaced_launcher), "toggle"]


def test_install_needs_the_launcher(fake_desktop: dict[str, str]) -> None:
    result = run_shortcut(fake_desktop, "install")
    assert result.returncode != 0
    assert "--launcher" in result.stderr
    assert logged_writes(fake_desktop) == []


def test_install_refuses_a_launcher_that_is_not_executable(fake_desktop: dict[str, str], tmp_path: Path) -> None:
    result = run_shortcut(fake_desktop, "install", "--launcher", str(tmp_path / "absent" / "duotape"))
    assert result.returncode != 0
    assert "absent" in result.stderr
    assert logged_writes(fake_desktop) == []


def test_install_on_a_desktop_without_gnome_settings_fails(fake_desktop: dict[str, str], launcher: Path) -> None:
    other_desktop = {**fake_desktop, NO_GNOME_ENV_VAR: "1"}
    result = run_shortcut(other_desktop, "install", "--launcher", str(launcher))
    assert result.returncode != 0
    # It names the cause and points to the README, rather than a failed read of GNOME's keys.
    assert "no GNOME media-keys settings" in result.stderr
    assert logged_writes(other_desktop) == []


def test_uninstall_leaves_no_empty_entry(fake_desktop: dict[str, str]) -> None:
    set_custom_list(fake_desktop, repr([DUOTAPE_KEYBINDING_PATH]))
    result = run_shortcut(fake_desktop, "uninstall")
    assert result.returncode == 0, result.stderr
    assert read_custom_list(fake_desktop) == "[]"


def test_uninstall_without_a_duotape_shortcut_changes_nothing(fake_desktop: dict[str, str]) -> None:
    set_custom_list(fake_desktop, repr([OTHER_KEYBINDING_PATH]))
    result = run_shortcut(fake_desktop, "uninstall")
    assert result.returncode == 0, result.stderr
    assert "no duotape shortcut" in result.stdout
    assert logged_writes(fake_desktop) == []


def test_uninstall_on_a_desktop_without_gnome_settings_changes_nothing(fake_desktop: dict[str, str]) -> None:
    other_desktop = {**fake_desktop, NO_GNOME_ENV_VAR: "1"}
    result = run_shortcut(other_desktop, "uninstall")
    assert result.returncode == 0, result.stderr
    assert "no duotape shortcut" in result.stdout
    # It does not ask for GNOME's keys there at all (gsettings would complain of a missing schema).
    assert result.stderr == ""
    assert logged_writes(other_desktop) == []


def test_install_with_an_unreadable_shortcut_list_changes_nothing(fake_desktop: dict[str, str], launcher: Path) -> None:
    # Read as empty, it would be written back holding only duotape's path: every other custom shortcut gone.
    set_custom_list(fake_desktop, "not a list")
    result = run_shortcut(fake_desktop, "install", "--launcher", str(launcher))
    assert result.returncode != 0
    assert "cannot read" in result.stderr
    assert logged_writes(fake_desktop) == []


def test_uninstall_with_an_unreadable_shortcut_list_fails(fake_desktop: dict[str, str]) -> None:
    # Read as empty, it would report "no duotape shortcut" while one may still be registered.
    set_custom_list(fake_desktop, "not a list")
    result = run_shortcut(fake_desktop, "uninstall")
    assert result.returncode != 0
    assert "cannot read" in result.stderr
    assert logged_writes(fake_desktop) == []
