"""Finding the ``duotape`` command that the systemd units, the launcher entry and the GNOME shortcut run."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from duotape.launcher_location import LAUNCHER_NAME, LauncherNotFoundError, find_launcher, launcher_path

CHECKOUT_LAUNCHER = Path(__file__).resolve().parent.parent / "bin" / "duotape"


def make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("#!/bin/sh\n", encoding="utf-8")
    path.chmod(0o755)
    return path


def no_command_on_path(name: str) -> str | None:
    return None


def test_the_command_that_started_duotape_is_the_launcher(tmp_path: Path) -> None:
    launcher = make_executable(tmp_path / "bin" / "duotape")
    assert find_launcher(str(launcher), str(tmp_path / "python3"), no_command_on_path) == launcher


def test_a_relative_command_is_made_absolute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    launcher = make_executable(tmp_path / "bin" / "duotape")
    monkeypatch.chdir(tmp_path)
    assert find_launcher("bin/duotape", str(tmp_path / "python3"), no_command_on_path) == launcher


def test_a_symlinked_command_is_kept_as_the_link(tmp_path: Path) -> None:
    # ~/.local/bin/duotape stays valid across a pipx upgrade; the venv path behind it is pipx's business.
    venv_launcher = make_executable(tmp_path / "venv" / "bin" / "duotape")
    link = tmp_path / "local-bin" / "duotape"
    link.parent.mkdir()
    link.symlink_to(venv_launcher)
    assert find_launcher(str(link), str(tmp_path / "venv" / "bin" / "python3"), no_command_on_path) == link


def test_python_m_duotape_uses_the_command_next_to_the_interpreter(tmp_path: Path) -> None:
    venv_bin = tmp_path / "venv" / "bin"
    launcher = make_executable(venv_bin / "duotape")
    module_path = tmp_path / "venv" / "lib" / "duotape" / "__main__.py"
    assert find_launcher(str(module_path), str(venv_bin / "python3"), no_command_on_path) == launcher


def test_the_interpreter_is_not_followed_out_of_its_venv(tmp_path: Path) -> None:
    # A venv's python links to the system's; the duotape beside the system's would be another installation.
    system_python = make_executable(tmp_path / "usr" / "bin" / "python3")
    make_executable(tmp_path / "usr" / "bin" / "duotape")
    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    (venv_bin / "python3").symlink_to(system_python)
    venv_launcher = make_executable(venv_bin / "duotape")
    assert find_launcher("-c", str(venv_bin / "python3"), no_command_on_path) == venv_launcher


def test_without_a_command_next_to_the_interpreter_the_one_on_path_is_used(tmp_path: Path) -> None:
    on_path = make_executable(tmp_path / "path-bin" / "duotape")

    def find_on_path(name: str) -> str | None:
        return str(on_path) if name == LAUNCHER_NAME else None

    assert find_launcher("-c", str(tmp_path / "usr" / "bin" / "python3"), find_on_path) == on_path


def test_a_program_of_another_name_is_not_taken_for_the_launcher(tmp_path: Path) -> None:
    # Under pytest, argv[0] is pytest's own executable.
    other_program = make_executable(tmp_path / "bin" / "pytest")
    with pytest.raises(LauncherNotFoundError):
        find_launcher(str(other_program), str(tmp_path / "python3"), no_command_on_path)


def test_a_duotape_file_that_is_not_executable_is_passed_over(tmp_path: Path) -> None:
    not_executable = tmp_path / "bin" / "duotape"
    not_executable.parent.mkdir()
    not_executable.write_text("", encoding="utf-8")
    venv_launcher = make_executable(tmp_path / "venv" / "bin" / "duotape")
    found = find_launcher(str(not_executable), str(tmp_path / "venv" / "bin" / "python3"), no_command_on_path)
    assert found == venv_launcher


def test_no_launcher_anywhere_is_an_error_that_says_how_to_run_duotape(tmp_path: Path) -> None:
    with pytest.raises(LauncherNotFoundError, match="through its duotape command"):
        find_launcher("-c", str(tmp_path / "python3"), no_command_on_path)


def test_run_from_a_checkout_the_checkouts_launcher_is_found(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "argv", [str(CHECKOUT_LAUNCHER), "status"])
    assert launcher_path() == CHECKOUT_LAUNCHER
