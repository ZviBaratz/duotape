"""A command run with a time limit: its output is captured, and past the limit it is ended and reaped."""

from __future__ import annotations

import shlex
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import FrameType
from typing import Any

import pytest

from duotape.time_limited_process import run_with_time_limit

# Small enough to keep each test well under a second, large enough for a child to start under load.
TINY_TIME_LIMIT_S = 0.3
TINY_STOP_GRACE_S = 0.1
# A test whose child should have been ended at TINY_TIME_LIMIT_S fails if it takes this long.
SLOWEST_STOP_S = 5.0
SLEEPS_FOR_A_MINUTE = [sys.executable, "-c", "import time; time.sleep(60)"]
LARGE_OUTPUT_CHARS = 1_000_000
# How soon a stand-in for the unit's stop signal arrives while the command runs.
STOP_SIGNAL_DELAY_S = 0.3
STOP_SIGNAL_EXIT_STATUS = 128 + signal.SIGTERM
READINESS_POLL_INTERVAL_S = 0.01


def ignores_sigterm_once_ready(ready_file: Path) -> list[str]:
    """Return a command that ignores SIGTERM, then creates ``ready_file``, then sleeps for a minute.

    The ignoring passes on to sleep through exec, so only SIGKILL ends it.
    """
    shell_script = f"trap '' TERM; : > {shlex.quote(str(ready_file))}; exec sleep 60"
    return ["/bin/sh", "-c", shell_script]


def wait_for_file(path: Path) -> None:
    """Wait until ``path`` exists, failing the test after SLOWEST_STOP_S."""
    deadline_s = time.monotonic() + SLOWEST_STOP_S
    while not path.exists():
        assert time.monotonic() < deadline_s, f"{path.name} never appeared"
        time.sleep(READINESS_POLL_INTERVAL_S)


@pytest.fixture
def started_processes(monkeypatch: pytest.MonkeyPatch) -> list[subprocess.Popen[str]]:
    """Note every process started through subprocess.Popen, so a test can check how each one ended."""
    processes: list[subprocess.Popen[str]] = []
    real_popen = subprocess.Popen

    class NotedPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, *arguments: Any, **options: Any) -> None:
            super().__init__(*arguments, **options)
            processes.append(self)

    monkeypatch.setattr(subprocess, "Popen", NotedPopen)
    return processes


def test_a_command_that_ends_in_time_gives_its_exit_status_and_output(tmp_path: Path) -> None:
    prints_on_both = [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"]
    completed = run_with_time_limit(prints_on_both, time_limit_s=SLOWEST_STOP_S, cwd=tmp_path, env=None)
    assert (completed.returncode, completed.stdout, completed.stderr) == (3, "out\n", "err\n")


def test_a_command_without_a_time_limit_runs_to_its_end(tmp_path: Path) -> None:
    completed = run_with_time_limit([sys.executable, "-c", "print('done')"], time_limit_s=None, cwd=tmp_path, env=None)
    assert (completed.returncode, completed.stdout) == (0, "done\n")


def test_a_command_that_writes_more_than_a_pipe_holds_is_not_held_up(tmp_path: Path) -> None:
    # An unread pipe fills at 64 KiB and blocks its writer: the output is read while the command runs.
    writes_a_lot = [sys.executable, "-c", f"import sys; sys.stderr.write('x' * {LARGE_OUTPUT_CHARS})"]
    completed = run_with_time_limit(writes_a_lot, time_limit_s=SLOWEST_STOP_S, cwd=tmp_path, env=None)
    assert len(completed.stderr) == LARGE_OUTPUT_CHARS


def test_a_command_past_its_time_limit_is_ended_with_sigterm_and_reaped(
    tmp_path: Path, started_processes: list[subprocess.Popen[str]]
) -> None:
    started_s = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_with_time_limit(SLEEPS_FOR_A_MINUTE, time_limit_s=TINY_TIME_LIMIT_S, cwd=tmp_path, env=None)
    assert time.monotonic() - started_s < SLOWEST_STOP_S
    (process,) = started_processes
    # A return code is set only once the process has been waited for, so it is no zombie.
    assert process.returncode == -signal.SIGTERM


def test_a_command_that_ignores_sigterm_is_killed_after_the_grace_period(
    tmp_path: Path, started_processes: list[subprocess.Popen[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    ready_file = tmp_path / "ignoring-sigterm"
    noted_popen = subprocess.Popen

    class PopenThatWaitsUntilReady(noted_popen):  # type: ignore[misc, valid-type]
        # The time limit starts once the command says it is ready, so even under load SIGTERM comes after the trap.
        def __init__(self, *arguments: Any, **options: Any) -> None:
            super().__init__(*arguments, **options)
            wait_for_file(ready_file)

    monkeypatch.setattr(subprocess, "Popen", PopenThatWaitsUntilReady)
    started_s = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_with_time_limit(
            ignores_sigterm_once_ready(ready_file), time_limit_s=TINY_TIME_LIMIT_S, cwd=tmp_path, env=None,
            stop_grace_s=TINY_STOP_GRACE_S,
        )  # fmt: skip
    assert time.monotonic() - started_s < SLOWEST_STOP_S
    (process,) = started_processes
    assert process.returncode == -signal.SIGKILL


def test_a_stop_signal_during_the_run_ends_and_reaps_the_command_before_it_leaves(
    tmp_path: Path, started_processes: list[subprocess.Popen[str]]
) -> None:
    # The unit turns its stop signal into SystemExit; the work folder is removed as it unwinds, so the command must be
    # gone by then. SIGALRM stands in for the stop signal, with no time limit, as in the unit's wait.
    def exit_as_a_stop_signal_does(_signal_number: int, _frame: FrameType | None) -> None:
        raise SystemExit(STOP_SIGNAL_EXIT_STATUS)

    previous_handler = signal.signal(signal.SIGALRM, exit_as_a_stop_signal_does)
    started_s = time.monotonic()
    try:
        signal.setitimer(signal.ITIMER_REAL, STOP_SIGNAL_DELAY_S)
        with pytest.raises(SystemExit):
            run_with_time_limit(SLEEPS_FOR_A_MINUTE, time_limit_s=None, cwd=tmp_path, env=None)
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous_handler)
    assert time.monotonic() - started_s < SLOWEST_STOP_S
    (process,) = started_processes
    assert process.returncode == -signal.SIGTERM
