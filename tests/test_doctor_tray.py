"""Which launcher entry is in effect, and how ``doctor`` reads it."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from duotape.doctor_tray import LauncherEntry, find_launcher_entry, read_tray_unit_state
from duotape.systemd_units import SystemctlMissingError

ENTRY_FILE = "applications/duotape.desktop"


def write_entry(share_dir: Path, exec_line: str) -> Path:
    entry = share_dir / ENTRY_FILE
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(f"[Desktop Entry]\nName=duotape\nExec={exec_line}\n", encoding="utf-8")
    return entry


@pytest.fixture
def xdg_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    dirs = {"home": tmp_path / "home", "first": tmp_path / "first", "second": tmp_path / "second"}
    monkeypatch.setenv("XDG_DATA_HOME", str(dirs["home"]))
    monkeypatch.setenv("XDG_DATA_DIRS", f"{dirs['first']}::{dirs['second']}")
    return dirs


def test_the_user_entry_is_in_effect_before_any_system_entry(xdg_dirs: dict[str, Path]) -> None:
    user_entry = write_entry(xdg_dirs["home"], "duotape tray")
    write_entry(xdg_dirs["first"], "duotape toggle")
    assert find_launcher_entry() == LauncherEntry(user_entry, "duotape tray")


def test_the_first_data_dir_with_an_entry_wins(xdg_dirs: dict[str, Path]) -> None:
    first_entry = write_entry(xdg_dirs["first"], "duotape tray")
    write_entry(xdg_dirs["second"], "duotape toggle")
    assert find_launcher_entry() == LauncherEntry(first_entry, "duotape tray")


def test_a_later_data_dir_is_searched_when_earlier_ones_have_no_entry(xdg_dirs: dict[str, Path]) -> None:
    second_entry = write_entry(xdg_dirs["second"], "duotape toggle")
    assert find_launcher_entry() == LauncherEntry(second_entry, "duotape toggle")


def test_no_entry_anywhere_finds_none(xdg_dirs: dict[str, Path]) -> None:
    assert find_launcher_entry() is None


def test_an_entry_without_a_main_exec_finds_none(xdg_dirs: dict[str, Path]) -> None:
    entry = xdg_dirs["home"] / ENTRY_FILE
    entry.parent.mkdir(parents=True)
    entry.write_text("[Desktop Entry]\nName=duotape\n", encoding="utf-8")
    assert find_launcher_entry() is None


@pytest.mark.parametrize("unset_value", [None, ""])
def test_the_default_data_dirs_are_usr_local_share_and_usr_share(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unset_value: str | None
) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home"))
    if unset_value is None:
        monkeypatch.delenv("XDG_DATA_DIRS", raising=False)
    else:
        monkeypatch.setenv("XDG_DATA_DIRS", unset_value)
    probed_paths: list[str] = []

    def probe_without_touching_the_machine(path: str) -> bool:
        probed_paths.append(str(path))
        return False

    # Nothing here may look at the real /usr: the spy answers for every path.
    monkeypatch.setattr(os.path, "isfile", probe_without_touching_the_machine)
    assert find_launcher_entry() is None
    assert probed_paths == [
        str(tmp_path / "home" / ENTRY_FILE),
        "/usr/local/share/" + ENTRY_FILE,
        "/usr/share/" + ENTRY_FILE,
    ]


def test_a_data_dir_that_cannot_be_searched_does_not_stop_doctor(
    xdg_dirs: dict[str, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # os.path.isfile answers False for what it cannot reach; Path.is_file raised on Python 3.11 to 3.13.
    second_entry = write_entry(xdg_dirs["second"], "duotape toggle")
    xdg_dirs["first"].mkdir()
    xdg_dirs["first"].chmod(0)
    try:
        assert find_launcher_entry() == LauncherEntry(second_entry, "duotape toggle")
    finally:
        xdg_dirs["first"].chmod(0o700)


def test_the_tray_app_reads_as_not_running_where_systemctl_is_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    def systemctl_is_missing(unit: str) -> str:
        raise SystemctlMissingError("systemctl is not installed")

    monkeypatch.setattr("duotape.doctor_tray.unit_active_state", systemctl_is_missing)
    assert read_tray_unit_state() == "inactive"
