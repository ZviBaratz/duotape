"""Stand-ins for the desktop tools duotape runs (``gsettings``, ``update-desktop-database``), put first on PATH.

The real ``gsettings`` would change the desktop's actual shortcuts, so every test that can reach it installs this
one instead, and sets ``GSETTINGS_BACKEND=memory`` in case anything gets past it.
"""

from __future__ import annotations

import os
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

DUOTAPE_KEYBINDING_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/duotape/"
OTHER_KEYBINDING_PATH = "/org/gnome/settings-daemon/plugins/media-keys/custom-keybindings/custom0/"
CUSTOM_KEYBINDING_SCHEMA = "org.gnome.settings-daemon.plugins.media-keys.custom-keybinding"
CUSTOM_LIST_FILE_NAME = "org.gnome.settings-daemon.plugins.media-keys__custom-keybindings"
GSETTINGS_WRITE_LOG_FILE_NAME = "writes.log"
DESKTOP_DATABASE_LOG_FILE_NAME = "update-desktop-database.log"
STORE_ENV_VAR = "FAKE_GSETTINGS_STORE"
NO_GNOME_ENV_VAR = "FAKE_GSETTINGS_NO_GNOME"

# Keeps each "schema key" value in a file and logs every write, so a script's reads and writes can be checked. With
# FAKE_GSETTINGS_NO_GNOME set, it has no GNOME media-keys schema (another desktop). Its schema list is long, as the
# real one is, so a reader that stops at the first match breaks its pipe.
FAKE_GSETTINGS = """#!/usr/bin/env bash
store="$FAKE_GSETTINGS_STORE"
key_file() { printf '%s/%s__%s' "$store" "$(printf '%s' "$1" | tr '/:' '__')" "$2"; }
case "$1" in
  list-schemas)
    [[ -n "${FAKE_GSETTINGS_NO_GNOME:-}" ]] || echo org.gnome.settings-daemon.plugins.media-keys
    seq -f 'org.example.schema%g' 1 100000 ;;
  get)
    # Like the real one, it has no GNOME keys on another desktop.
    if [[ -n "${FAKE_GSETTINGS_NO_GNOME:-}" && "$2" == org.gnome.settings-daemon.* ]]; then
      echo "No such schema “${2%%:*}”" >&2; exit 1
    fi
    # An unset key reads as its default: an empty list for the shortcut list, an empty string otherwise.
    if [[ -f "$(key_file "$2" "$3")" ]]; then cat "$(key_file "$2" "$3")"
    elif [[ "$3" == custom-keybindings ]]; then echo "@as []"
    else echo "''"; fi ;;
  set) printf '%s\\n' "$*" >> "$store/writes.log"; printf '%s\\n' "$4" > "$(key_file "$2" "$3")" ;;
  reset) printf '%s\\n' "$*" >> "$store/writes.log"; rm -f "$(key_file "$2" "$3")" ;;
  list-recursively) ;;
esac
"""
FAKE_DESKTOP_DATABASE_TOOL = """#!/bin/sh
printf '%s\\n' "$*" >> "$FAKE_GSETTINGS_STORE/update-desktop-database.log"
"""


def _write_tool(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    path.chmod(0o755)
    return path


def install_fake_gsettings(bin_dir: Path) -> Path:
    """Write the fake ``gsettings`` into ``bin_dir``; return its path."""
    return _write_tool(bin_dir / "gsettings", FAKE_GSETTINGS)


def install_fake_desktop_database_tool(bin_dir: Path) -> Path:
    """Write a fake ``update-desktop-database`` that logs its arguments; return its path."""
    return _write_tool(bin_dir / "update-desktop-database", FAKE_DESKTOP_DATABASE_TOOL)


def set_custom_list(store: Path, value: str) -> None:
    """Set the fake's list of custom keybinding paths (a GVariant text such as ``@as []``)."""
    (store / CUSTOM_LIST_FILE_NAME).write_text(f"{value}\n")


def read_custom_list(store: Path) -> str:
    """Return the fake's list of custom keybinding paths, as last written."""
    return (store / CUSTOM_LIST_FILE_NAME).read_text().strip()


def read_duotape_shortcut_key(store: Path, key: str) -> str:
    """Return one key (``name``, ``command`` or ``binding``) of duotape's custom keybinding."""
    schema_file_part = f"{CUSTOM_KEYBINDING_SCHEMA}:{DUOTAPE_KEYBINDING_PATH}".replace("/", "_").replace(":", "_")
    return (store / f"{schema_file_part}__{key}").read_text().strip()


def logged_gsettings_writes(store: Path) -> list[str]:
    """Return every ``set`` and ``reset`` the fake received, in order."""
    write_log = store / GSETTINGS_WRITE_LOG_FILE_NAME
    return write_log.read_text().splitlines() if write_log.exists() else []


def logged_desktop_database_runs(store: Path) -> list[str]:
    """Return the arguments of every run of the fake ``update-desktop-database``."""
    run_log = store / DESKTOP_DATABASE_LOG_FILE_NAME
    return run_log.read_text().splitlines() if run_log.exists() else []


@dataclass(frozen=True)
class TrialDesktop:
    """A user's home and XDG folders in a temporary folder, with the fake tools' shared store."""

    home: Path
    data_home: Path
    config_home: Path
    store: Path

    @property
    def applications_dir(self) -> Path:
        return self.data_home / "applications"

    @property
    def desktop_entry(self) -> Path:
        return self.applications_dir / "duotape.desktop"

    @property
    def icons_dir(self) -> Path:
        return self.data_home / "icons" / "hicolor" / "scalable" / "apps"

    @property
    def icon_theme_dir(self) -> Path:
        return self.data_home / "icons" / "hicolor"

    @property
    def config_file(self) -> Path:
        return self.config_home / "duotape" / "config.toml"

    @property
    def control_script(self) -> Path:
        return self.data_home / "duotape" / "obs" / "duotape-control.lua"

    @property
    def obs_config_dir(self) -> Path:
        return self.config_home / "obs-studio"


@pytest.fixture
def trial_desktop(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TrialDesktop:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    install_fake_gsettings(bin_dir)
    install_fake_desktop_database_tool(bin_dir)
    desktop = TrialDesktop(
        home=tmp_path / "home", data_home=tmp_path / "data", config_home=tmp_path / "config", store=tmp_path / "store"
    )
    desktop.home.mkdir()
    desktop.store.mkdir()
    monkeypatch.setenv("HOME", str(desktop.home))
    monkeypatch.setenv("XDG_DATA_HOME", str(desktop.data_home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(desktop.config_home))
    monkeypatch.delenv("DUOTAPE_CONFIG", raising=False)
    # An install may run over ssh, without a login session.
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    monkeypatch.setenv("GSETTINGS_BACKEND", "memory")
    monkeypatch.setenv(STORE_ENV_VAR, str(desktop.store))
    # Whatever a test does, uninstall-desktop reads the tray app's unit from here, never from the real systemd.
    monkeypatch.setattr(
        "duotape.systemd_units._run_systemctl",
        lambda arguments: subprocess.CompletedProcess(list(arguments), 0, stdout="inactive\n", stderr=""),
    )
    return desktop


@pytest.fixture
def without_desktop_tools(trial_desktop: TrialDesktop, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Leave only an empty folder on PATH: no gsettings and no update-desktop-database (after ``trial_desktop``)."""
    empty_bin_dir = tmp_path / "empty-bin"
    empty_bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(empty_bin_dir))
