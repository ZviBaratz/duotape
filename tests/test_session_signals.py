"""The supervisor's handling of real stop signals, run in a child process (see ``signal_session_child.py``).

A child process keeps the signal handlers and the umask that ``run()`` installs out of pytest itself. GLib's signal
sources need no display and no session bus.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from system_requirements import needs_gi

# The child runs GLib's main loop.
pytestmark = needs_gi

TESTS_DIR = Path(__file__).resolve().parent
SOURCE_DIR = TESTS_DIR.parent / "src"
CHILD_SCRIPT = TESTS_DIR / "signal_session_child.py"
CHILD_TIMEOUT_S = 5


def run_session_in_a_child_process(scenario: str, work_dir: Path) -> subprocess.CompletedProcess[str]:
    environment = {**os.environ, "PYTHONPATH": f"{SOURCE_DIR}{os.pathsep}{TESTS_DIR}"}
    child_command = [sys.executable, str(CHILD_SCRIPT), scenario, str(work_dir)]
    try:
        return subprocess.run(
            child_command, capture_output=True, text=True, timeout=CHILD_TIMEOUT_S, env=environment, check=False
        )
    except subprocess.TimeoutExpired:
        pytest.fail(f"the supervisor was still running {CHILD_TIMEOUT_S} s after its stop signal")


def test_a_stop_signal_that_arrives_as_the_main_loop_starts_still_stops_the_session(tmp_path: Path) -> None:
    # The signal lands after run() checked for one and before GLib listens: it used to be lost, so the supervisor
    # recorded on until systemd killed it.
    completed = run_session_in_a_child_process("signal-before-loop", tmp_path)
    assert (completed.returncode, completed.stdout.strip()) == (0, "saved"), completed.stderr


def test_a_second_stop_signal_during_the_save_does_not_kill_the_supervisor(tmp_path: Path) -> None:
    # GLib restores a signal's default action once its last source is removed, so a second SIGINT used to kill the
    # supervisor in the middle of saving.
    completed = run_session_in_a_child_process("second-signal-during-save", tmp_path)
    assert (completed.returncode, completed.stdout.strip()) == (0, "saved"), completed.stderr


def test_a_stop_signal_that_lands_during_a_health_check_ends_as_a_clean_stop(tmp_path: Path) -> None:
    # ffmpeg gets the unit's stop signal too, so the health check running at that moment finds it gone. With a real
    # GLib loop, serving the pending events must let the supervisor see its own signal, not a dead recorder.
    completed = run_session_in_a_child_process("stop-signal-during-health-check", tmp_path)
    assert (completed.returncode, completed.stdout.strip()) == (0, "saved"), completed.stderr
