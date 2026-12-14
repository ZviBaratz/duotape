"""``uninstall-desktop`` and the tray app: its unit, its first-launch marker and its autostart entry."""

from __future__ import annotations

import os
import signal
import stat
import subprocess
from pathlib import Path
from typing import Any

import pytest

from duotape import systemd_units
from duotape.config import Settings
from duotape.desktop_uninstall import MAX_AUTOSTART_ENTRY_BYTES, uninstall_desktop
from duotape.systemd_units import TRAY_UNIT, UnitError
from fake_desktop_tools import TrialDesktop
from test_desktop_install import set_up_obs_like_setup_obs

REAL_RUN_SYSTEMCTL = systemd_units._run_systemctl  # trial_desktop replaces it on the module; this is the original
AUTOSTART_ENTRY_NAME = "duotape.desktop"
HANG_GUARD_SECONDS = 10


def autostart_entry(desktop: TrialDesktop) -> Path:
    return desktop.config_home / "autostart" / AUTOSTART_ENTRY_NAME


def write_autostart_entry(desktop: TrialDesktop, exec_line: str) -> Path:
    entry = autostart_entry(desktop)
    entry.parent.mkdir(parents=True, exist_ok=True)
    entry.write_text(f"[Desktop Entry]\nType=Application\nName=duotape\nExec={exec_line}\n", encoding="utf-8")
    return entry


def marker_file(desktop: TrialDesktop) -> Path:
    return desktop.data_home / "duotape" / "tray-introduced"


class StopRecorder:
    """Stands in for systemd: a tray unit in ``state``, and a log of the stops asked for."""

    def __init__(self, state: str = "active", stop_error: UnitError | None = None) -> None:
        self.state = state
        self.stop_error = stop_error
        self.stopped_units: list[str] = []
        self.on_stop = lambda: None

    def unit_state(self, unit: str) -> str:
        assert unit == TRAY_UNIT
        return self.state

    def stop_unit(self, unit: str) -> None:
        self.on_stop()
        self.stopped_units.append(unit)
        if self.stop_error is not None:
            raise self.stop_error


def run_uninstall(systemd: StopRecorder) -> bool:
    return uninstall_desktop(stop_unit=systemd.stop_unit, unit_state=systemd.unit_state)


@pytest.mark.parametrize("state", ["activating", "active", "reloading"])
def test_uninstall_stops_the_tray_app(
    trial_desktop: TrialDesktop, state: str, capsys: pytest.CaptureFixture[str]
) -> None:
    systemd = StopRecorder(state)
    assert run_uninstall(systemd) is True
    assert systemd.stopped_units == [TRAY_UNIT]
    assert "stopped the duotape tray app" in capsys.readouterr().out


@pytest.mark.parametrize("state", ["inactive", "failed", "deactivating"])
def test_uninstall_leaves_a_tray_app_that_is_not_running_alone(trial_desktop: TrialDesktop, state: str) -> None:
    systemd = StopRecorder(state)
    assert run_uninstall(systemd) is True
    assert systemd.stopped_units == []


def test_uninstall_stops_the_tray_app_before_removing_anything(trial_desktop: TrialDesktop) -> None:
    trial_desktop.applications_dir.mkdir(parents=True)
    trial_desktop.desktop_entry.write_text("[Desktop Entry]\n", encoding="utf-8")
    autostart = write_autostart_entry(trial_desktop, "duotape tray")
    marker_file(trial_desktop).parent.mkdir(parents=True)
    marker_file(trial_desktop).write_text("", encoding="utf-8")
    set_up_obs_like_setup_obs(trial_desktop, Settings())
    meeting_profile = trial_desktop.obs_config_dir / "basic" / "profiles" / "Meeting"
    still_present_when_stopped: list[bool] = []
    systemd = StopRecorder()
    systemd.on_stop = lambda: still_present_when_stopped.extend(
        [
            trial_desktop.desktop_entry.exists(),
            autostart.exists(),
            marker_file(trial_desktop).exists(),
            meeting_profile.exists(),
            trial_desktop.control_script.exists(),
        ]
    )
    assert uninstall_desktop(
        remove_obs_profile=True,
        is_obs_running=lambda: False,
        stop_unit=systemd.stop_unit,
        unit_state=systemd.unit_state,
    )
    assert still_present_when_stopped == [True] * 5


def test_a_tray_app_that_cannot_be_stopped_is_reported_and_fails_the_uninstall(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    trial_desktop.applications_dir.mkdir(parents=True)
    trial_desktop.desktop_entry.write_text("[Desktop Entry]\n", encoding="utf-8")
    systemd = StopRecorder(stop_error=UnitError("refused"))
    assert run_uninstall(systemd) is False
    assert "could not stop the duotape tray app: refused" in capsys.readouterr().err
    # The other steps still ran.
    assert not trial_desktop.desktop_entry.exists()


def use_real_systemctl_runner(monkeypatch: pytest.MonkeyPatch, systemctl_failure: Exception) -> None:
    """Put back the real ``_run_systemctl`` (``trial_desktop`` replaced it); running ``systemctl`` raises the failure.

    ``subprocess`` is shared by the whole process, so any other program still runs for real.
    """
    run_program = subprocess.run

    def run_with_failing_systemctl(arguments: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        if arguments[0] == "systemctl":
            raise systemctl_failure
        return run_program(arguments, **options)

    monkeypatch.setattr(systemd_units, "_run_systemctl", REAL_RUN_SYSTEMCTL)
    monkeypatch.setattr(subprocess, "run", run_with_failing_systemctl)


def test_uninstall_succeeds_silently_where_systemctl_is_not_installed(
    trial_desktop: TrialDesktop, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use_real_systemctl_runner(monkeypatch, FileNotFoundError("systemctl"))
    trial_desktop.applications_dir.mkdir(parents=True)
    trial_desktop.desktop_entry.write_text("[Desktop Entry]\n", encoding="utf-8")
    assert uninstall_desktop(stop_unit=StopRecorder().stop_unit) is True
    assert not trial_desktop.desktop_entry.exists()
    assert "tray app" not in capsys.readouterr().err


def test_a_systemctl_that_times_out_is_reported_and_fails_the_uninstall(
    trial_desktop: TrialDesktop, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    use_real_systemctl_runner(monkeypatch, subprocess.TimeoutExpired("systemctl", 1))
    assert uninstall_desktop(stop_unit=StopRecorder().stop_unit) is False
    assert "could not stop the duotape tray app: systemctl did not answer" in capsys.readouterr().err


def test_uninstall_removes_the_first_launch_marker_and_the_data_folder_it_leaves_empty(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    marker_file(trial_desktop).parent.mkdir(parents=True)
    marker_file(trial_desktop).write_text("", encoding="utf-8")
    assert run_uninstall(StopRecorder("inactive")) is True
    assert not marker_file(trial_desktop).exists()
    assert not (trial_desktop.data_home / "duotape").exists()
    assert f"removed {marker_file(trial_desktop)}" in capsys.readouterr().out


def test_uninstall_keeps_the_data_folder_when_something_else_is_in_it(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    whisper_build = trial_desktop.data_home / "duotape" / "whisper" / "bin" / "whisper-cli"
    whisper_build.parent.mkdir(parents=True)
    whisper_build.write_text("x", encoding="utf-8")
    marker_file(trial_desktop).write_text("", encoding="utf-8")
    assert run_uninstall(StopRecorder("inactive")) is True
    assert not marker_file(trial_desktop).exists()
    assert whisper_build.exists()
    assert "kept" in capsys.readouterr().out


def test_uninstall_does_not_remove_a_marker_that_is_a_symbolic_link(
    trial_desktop: TrialDesktop, tmp_path: Path
) -> None:
    precious = tmp_path / "precious"
    precious.write_text("mine", encoding="utf-8")
    marker_file(trial_desktop).parent.mkdir(parents=True)
    marker_file(trial_desktop).symlink_to(precious)
    assert run_uninstall(StopRecorder("inactive")) is True
    assert marker_file(trial_desktop).is_symlink()
    assert precious.read_text(encoding="utf-8") == "mine"


def test_uninstall_does_not_remove_a_marker_that_is_a_folder(trial_desktop: TrialDesktop) -> None:
    kept_inside = marker_file(trial_desktop) / "notes.txt"
    kept_inside.parent.mkdir(parents=True)
    kept_inside.write_text("mine", encoding="utf-8")
    assert run_uninstall(StopRecorder("inactive")) is True
    assert kept_inside.read_text(encoding="utf-8") == "mine"


def test_uninstall_removes_an_autostart_entry_that_runs_duotape(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = write_autostart_entry(trial_desktop, "/home/me/.local/bin/duotape tray")
    assert run_uninstall(StopRecorder("inactive")) is True
    assert not entry.exists()
    assert f"removed {entry}" in capsys.readouterr().out


def test_uninstall_removes_an_autostart_entry_whose_quoted_path_has_spaces(trial_desktop: TrialDesktop) -> None:
    entry = write_autostart_entry(trial_desktop, '"/home/me/my tools/duotape" tray')
    assert run_uninstall(StopRecorder("inactive")) is True
    assert not entry.exists()


def test_uninstall_keeps_an_autostart_entry_of_something_else(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = write_autostart_entry(trial_desktop, "/usr/bin/other-duotape-helper --start")
    assert run_uninstall(StopRecorder("inactive")) is True
    assert entry.exists()
    assert f"kept {entry}: it runs other-duotape-helper, not duotape" in capsys.readouterr().out


@pytest.mark.parametrize(
    "exec_line", [None, "", '"unclosed quote', "/"], ids=["no Exec", "empty Exec", "unsplittable Exec", "no program"]
)
def test_uninstall_keeps_an_autostart_entry_without_a_usable_exec_line(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str], exec_line: str | None
) -> None:
    entry = autostart_entry(trial_desktop)
    entry.parent.mkdir(parents=True)
    exec_entry_line = "" if exec_line is None else f"Exec={exec_line}\n"
    entry.write_text(f"[Desktop Entry]\nType=Application\nName=duotape\n{exec_entry_line}", encoding="utf-8")
    assert run_uninstall(StopRecorder("inactive")) is True
    assert entry.exists()
    output_lines = capsys.readouterr().out.splitlines()
    assert f"kept {entry}: it has no usable Exec line" in output_lines


def test_uninstall_keeps_an_autostart_entry_whose_program_only_starts_with_duotape(trial_desktop: TrialDesktop) -> None:
    entry = write_autostart_entry(trial_desktop, "/usr/bin/duotape-other --start")
    assert run_uninstall(StopRecorder("inactive")) is True
    assert entry.exists()


def test_uninstall_keeps_an_autostart_entry_that_only_an_action_runs_duotape_in(trial_desktop: TrialDesktop) -> None:
    entry = autostart_entry(trial_desktop)
    entry.parent.mkdir(parents=True)
    entry.write_text(
        "[Desktop Entry]\nExec=/usr/bin/other\n\n[Desktop Action a]\nExec=/usr/bin/duotape tray\n", encoding="utf-8"
    )
    assert run_uninstall(StopRecorder("inactive")) is True
    assert entry.exists()


def test_uninstall_unlinks_an_autostart_symbolic_link_and_leaves_its_target(
    trial_desktop: TrialDesktop, tmp_path: Path
) -> None:
    target = tmp_path / "dotfiles" / "duotape.desktop"
    target.parent.mkdir()
    target.write_text("[Desktop Entry]\nExec=duotape tray\n", encoding="utf-8")
    entry = autostart_entry(trial_desktop)
    entry.parent.mkdir(parents=True)
    entry.symlink_to(target)
    assert run_uninstall(StopRecorder("inactive")) is True
    assert not entry.is_symlink()
    assert target.exists()


def test_uninstall_keeps_and_reports_an_autostart_entry_it_cannot_read(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = autostart_entry(trial_desktop)
    entry.mkdir(parents=True)  # reading a folder fails, whoever runs the test
    assert run_uninstall(StopRecorder("inactive")) is False
    assert entry.is_dir()
    assert f"kept {entry}: not a regular file" in capsys.readouterr().err


def test_uninstall_does_not_wait_for_an_autostart_fifo(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = autostart_entry(trial_desktop)
    entry.parent.mkdir(parents=True)
    os.mkfifo(entry)

    def stop_waiting(_signal_number: int, _frame: object) -> None:
        pytest.fail("uninstall-desktop is blocked reading a FIFO")

    previous_handler = signal.signal(signal.SIGALRM, stop_waiting)
    signal.alarm(HANG_GUARD_SECONDS)
    try:
        assert run_uninstall(StopRecorder("inactive")) is False
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous_handler)
    assert stat.S_ISFIFO(entry.lstat().st_mode)
    assert f"kept {entry}: not a regular file" in capsys.readouterr().err


def test_uninstall_keeps_and_reports_an_autostart_entry_over_the_size_cap(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    entry = write_autostart_entry(trial_desktop, "duotape tray")
    with entry.open("a", encoding="utf-8") as handle:
        handle.write("# " + "x" * MAX_AUTOSTART_ENTRY_BYTES + "\n")
    assert run_uninstall(StopRecorder("inactive")) is False
    assert entry.exists()
    assert f"kept {entry}: it is larger than {MAX_AUTOSTART_ENTRY_BYTES} bytes" in capsys.readouterr().err


def test_uninstall_reads_an_autostart_entry_in_one_bounded_read(
    trial_desktop: TrialDesktop, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_autostart_entry(trial_desktop, "duotape tray")
    read_sizes: list[int] = []
    original_open = Path.open

    class SizeRecordingFile:
        def __init__(self, handle) -> None:
            self.handle = handle

        def __enter__(self):
            return self

        def __exit__(self, *exc_info) -> None:
            self.handle.close()

        def read(self, size: int = -1) -> bytes:
            read_sizes.append(size)
            return self.handle.read(size)

    def open_recording(path: Path, mode: str = "r", *args, **kwargs):
        handle = original_open(path, mode, *args, **kwargs)
        return SizeRecordingFile(handle) if path.name == AUTOSTART_ENTRY_NAME and "b" in mode else handle

    monkeypatch.setattr(Path, "open", open_recording)
    assert run_uninstall(StopRecorder("inactive")) is True
    assert read_sizes == [MAX_AUTOSTART_ENTRY_BYTES + 1]


def test_uninstall_keeps_an_autostart_entry_that_links_to_a_folder(trial_desktop: TrialDesktop, tmp_path: Path) -> None:
    folder_target = tmp_path / "a-folder"
    folder_target.mkdir()
    entry = autostart_entry(trial_desktop)
    entry.parent.mkdir(parents=True)
    entry.symlink_to(folder_target)
    assert run_uninstall(StopRecorder("inactive")) is False
    assert entry.is_symlink()


def test_uninstall_without_an_autostart_entry_is_quiet(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    assert run_uninstall(StopRecorder("inactive")) is True
    assert "autostart" not in capsys.readouterr().out
    assert os.path.lexists(autostart_entry(trial_desktop)) is False
