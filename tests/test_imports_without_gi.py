"""CLAUDE.md's rule that PyGObject is imported only in a few named places, so the rest runs and tests without it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

SOURCE_DIR = Path(__file__).resolve().parent.parent / "src"
# Every module the command line loads before it shows a tray icon or a notification with buttons.
MODULES_THAT_MUST_NOT_NEED_GI = (
    "duotape.cli",
    "duotape.cli_dependencies",
    "duotape.cli_parser",
    "duotape.session",
    "duotape.session_runtime",
    "duotape.session_dependencies",
    "duotape.session_jobs",
    "duotape.session_discard",
    "duotape.session_health",
    "duotape.session_notices",
    "duotape.obs_backend",
    "duotape.obs_stop",
    "duotape.obs_tray_window",
    "duotape.after_session",
    "duotape.catch_up",
    "duotape.catch_up_unit",
    "duotape.discard",
    "duotape.discard_command",
    "duotape.session_wait",
    "duotape.status_command",
    "duotape.transcribe_command",
    "duotape.recording_commands",
    "duotape.listening_copy_command",
    "duotape.crash_recovery",
    "duotape.doctor",
    "duotape.doctor_report",
    "duotape.doctor_system",
    "duotape.doctor_tray",
    "duotape.desktop_exec",
    "duotape.due_work",
    "duotape.session_bus",
    "duotape.session_bus_checks",
    "duotape.file_manager",
    "duotape.file_opener",
    "duotape.folder_identity",
    "duotape.job_files",
    "duotape.job_units",
    "duotape.job_marks",
    "duotape.listening_copy",
    "duotape.listening_copy_job",
    "duotape.systemd_units",
    "duotape.tool_versions",
    "duotape.transcript_text",
    "duotape.transcription",
    "duotape.transcription_phase",
    "duotape.transcription_turn",
    "duotape.transcription_work_folder",
    "duotape.time_limited_process",
    "duotape.whisper_time_limit",
    "duotape.tray_resident",
    "duotape.tray_command",
    "duotape.notifications",
    "duotape.button_notice",
    "duotape.desktop_entry",
    "duotape.desktop_install",
    "duotape.desktop_uninstall",
    "duotape.launcher_location",
    "duotape.package_data",
    "duotape.recent_recordings",
    "duotape.glib_signals",
)
IMPORT_WITH_GI_BLOCKED = "import sys; sys.modules['gi'] = None; import importlib; importlib.import_module(sys.argv[1])"


@pytest.mark.parametrize("module_name", MODULES_THAT_MUST_NOT_NEED_GI)
def test_module_imports_without_pygobject(module_name: str) -> None:
    # A fresh interpreter, because pytest's own has usually imported gi already.
    environment = {**os.environ, "PYTHONPATH": str(SOURCE_DIR)}
    completed = subprocess.run(
        [sys.executable, "-c", IMPORT_WITH_GI_BLOCKED, module_name],
        capture_output=True,
        text=True,
        env=environment,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.strip().splitlines()[-1]
