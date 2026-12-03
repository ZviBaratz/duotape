from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from duotape.obs_installation import (
    ENGLISH_TRAY_LABELS,
    TrayLabels,
    find_obs_locale_dir,
    find_sandboxed_obs,
    installation_problem,
    is_obs_running,
    parse_obs_version,
    read_obs_version,
    read_tray_labels,
)


def make_proc(tmp_path: Path, process_names: dict[str, str]) -> Path:
    """Build a fake /proc with one folder per process id, each holding the process name in ``comm``."""
    proc_dir = tmp_path / "proc"
    proc_dir.mkdir()
    (proc_dir / "self").mkdir()  # not a process id: skipped
    for process_id, process_name in process_names.items():
        process_dir = proc_dir / process_id
        process_dir.mkdir()
        (process_dir / "comm").write_text(f"{process_name}\n", encoding="utf-8")
    return proc_dir


@pytest.mark.parametrize("process_name", ["obs", ".obs-wrapped"])
def test_obs_is_found_by_its_process_name(tmp_path: Path, process_name: str) -> None:
    # `.obs-wrapped` is the name NixOS gives the real binary behind its wrapper script.
    proc_dir = make_proc(tmp_path, {"100": "bash", "4242": process_name})
    assert is_obs_running(proc_dir)


def test_a_process_whose_name_only_starts_with_obs_is_not_obs(tmp_path: Path) -> None:
    proc_dir = make_proc(tmp_path, {"100": "obsidian", "101": "obs-cli"})
    assert not is_obs_running(proc_dir)


def test_a_process_that_ends_while_it_is_read_is_skipped(tmp_path: Path) -> None:
    proc_dir = make_proc(tmp_path, {"100": "bash"})
    (proc_dir / "200").mkdir()  # its comm vanished with the process
    assert not is_obs_running(proc_dir)


@pytest.mark.parametrize(
    ("output", "version"),
    [
        ("OBS Studio - 32.1.0-0ubuntu3\n", (32, 1, 0)),  # what Ubuntu 26.04's package prints (2026-11-25)
        ("OBS Studio - 30.2.0\n", (30, 2, 0)),
        ("OBS Studio - 31.0\n", (31, 0, 0)),
        ("obs: unrecognized option\n", None),
    ],
)
def test_the_version_is_read_from_obs_version(output: str, version: tuple[int, int, int] | None) -> None:
    assert parse_obs_version(output) == version


def fails_with(error: Exception):
    def run(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
        raise error

    return run


def exits_with(returncode: int, stdout: str):
    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    return run


@pytest.mark.parametrize(
    "run",
    [
        fails_with(FileNotFoundError("obs")),
        fails_with(subprocess.TimeoutExpired("obs", 10)),
        exits_with(1, "OBS Studio - 32.1.0\n"),
    ],
)
def test_a_version_that_cannot_be_read_is_none(run) -> None:
    assert read_obs_version(run=run) is None


def test_the_version_is_read_from_the_command() -> None:
    assert read_obs_version(run=exits_with(0, "OBS Studio - 32.1.0-0ubuntu3\n")) == (32, 1, 0)


def test_a_flatpak_obs_is_found(tmp_path: Path) -> None:
    user_apps_dir = tmp_path / "user-flatpak-apps"
    (user_apps_dir / "com.obsproject.Studio").mkdir(parents=True)
    sandbox = find_sandboxed_obs(flatpak_apps_dirs=(tmp_path / "system", user_apps_dir), snap_command=tmp_path / "none")
    assert sandbox == "Flatpak"


def test_a_snap_obs_is_found(tmp_path: Path) -> None:
    snap_command = tmp_path / "snap-bin" / "obs-studio"
    snap_command.parent.mkdir()
    snap_command.touch()
    assert find_sandboxed_obs(flatpak_apps_dirs=(tmp_path / "system",), snap_command=snap_command) == "Snap"


def test_no_sandboxed_obs(tmp_path: Path) -> None:
    assert find_sandboxed_obs(flatpak_apps_dirs=(tmp_path / "system",), snap_command=tmp_path / "none") is None


def problem(*, obs_path: str | None = "/usr/bin/obs", version=(32, 1, 0), sandbox: str | None = None) -> str | None:
    return installation_problem(
        which=lambda _command: obs_path, read_version=lambda: version, find_sandboxed=lambda: sandbox
    )


def test_no_obs_at_all_is_not_installed() -> None:
    reason = problem(obs_path=None)
    assert reason is not None and "not installed" in reason


@pytest.mark.parametrize("sandbox", ["Flatpak", "Snap"])
def test_a_sandboxed_obs_is_named(sandbox: str) -> None:
    # duotape starts `obs`, writes OBS's config and shares files under $XDG_RUNTIME_DIR: a sandboxed OBS sees none.
    reason = problem(obs_path=None, sandbox=sandbox)
    assert reason is not None
    assert sandbox in reason and "not supported" in reason and "distribution's" in reason


def test_an_obs_older_than_30_2_cannot_record_video() -> None:
    reason = problem(version=(30, 1, 2))
    assert reason is not None and "30.1.2" in reason and "30.2" in reason


@pytest.mark.parametrize("version", [(30, 2, 0), (32, 1, 0)])
def test_obs_30_2_and_later_can(version: tuple[int, int, int]) -> None:
    assert problem(version=version) is None


def test_an_unreadable_version_does_not_refuse_video() -> None:
    assert problem(version=None) is None


def write_locale(locale_dir: Path, language: str, show_label: str | None, hide_label: str | None) -> None:
    locale_dir.mkdir(parents=True, exist_ok=True)
    lines = ['Basic.Main.Scenes="Scenes"']
    if show_label is not None:
        lines.append(f'Basic.SystemTray.Show="{show_label}"')
    if hide_label is not None:
        lines.append(f'Basic.SystemTray.Hide="{hide_label}"')
    (locale_dir / f"{language}.ini").write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_the_tray_labels_of_every_language_are_read(tmp_path: Path) -> None:
    locale_dir = tmp_path / "locale"
    write_locale(locale_dir, "en-US", "Show", "Hide")
    write_locale(locale_dir, "de-DE", "Anzeigen", "Verstecken")
    write_locale(locale_dir, "en-GB", None, None)  # OBS falls back to English for a language without the keys
    labels = read_tray_labels(locale_dir)
    assert labels == TrayLabels(show=frozenset({"Show", "Anzeigen"}), hide=frozenset({"Hide", "Verstecken"}))


def test_without_locale_files_the_english_labels_remain(tmp_path: Path) -> None:
    assert read_tray_labels(tmp_path / "missing") == ENGLISH_TRAY_LABELS
    assert read_tray_labels(None) == ENGLISH_TRAY_LABELS


def test_the_locale_folder_is_found_next_to_the_obs_executable(tmp_path: Path) -> None:
    prefix = tmp_path / "usr"
    executable = prefix / "bin" / "obs"
    executable.parent.mkdir(parents=True)
    executable.touch()
    locale_dir = prefix / "share" / "obs" / "obs-studio" / "locale"
    locale_dir.mkdir(parents=True)
    link = tmp_path / "local-bin" / "obs"  # e.g. /usr/local/bin/obs -> /usr/bin/obs
    link.parent.mkdir()
    link.symlink_to(executable)
    assert find_obs_locale_dir(which=lambda _command: str(link)) == locale_dir


def test_no_obs_or_no_locale_folder_is_none(tmp_path: Path) -> None:
    assert find_obs_locale_dir(which=lambda _command: None) is None
    executable = tmp_path / "bin" / "obs"
    executable.parent.mkdir()
    executable.touch()
    assert find_obs_locale_dir(which=lambda _command: str(executable)) is None
