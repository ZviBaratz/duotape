"""Run a command to its end, or until a time limit, and then end it: SIGTERM, a short grace period, then SIGKILL.

``subprocess.run(timeout=...)`` would do the waiting, but it ends a command at its limit with SIGKILL straight away.
A command given SIGTERM first can exit as it chooses to; one that ignores it, or is stuck in a way SIGTERM cannot
reach, still gets SIGKILL once the grace period is over. Either way the process is reaped before the error leaves
here, so whoever removes its files next (the transcription's work folder) finds no process still writing them.

The same ending applies whatever leaves the wait early: a stop signal turned into ``SystemExit``, or Ctrl+C.
"""

from __future__ import annotations

import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path

__all__ = ["PROCESS_STOP_GRACE_S", "run_with_time_limit"]

# How long a command has to exit after SIGTERM before it is sent SIGKILL.
PROCESS_STOP_GRACE_S = 5.0


def run_with_time_limit(
    command: Sequence[str],
    *,
    time_limit_s: float | None,
    cwd: Path,
    env: Mapping[str, str] | None,
    stop_grace_s: float = PROCESS_STOP_GRACE_S,
) -> subprocess.CompletedProcess[str]:
    """Run a command with its output captured as text, and end it if it is still running at its time limit.

    Its output is read while it runs, so a command that writes more than a pipe holds is never held up.

    Parameters
    ----------
    command
        The program and its arguments.
    time_limit_s
        How long the command may run, in seconds; None for no limit.
    cwd
        The folder the command runs in.
    env
        Its environment; None for this process's own.
    stop_grace_s
        How long it has to exit after SIGTERM, at its limit, before it is sent SIGKILL.

    Returns
    -------
    subprocess.CompletedProcess[str]
        Its exit status and output; undecodable bytes are replaced.

    Raises
    ------
    subprocess.TimeoutExpired
        If it was still running at its time limit; it has been ended and reaped by then.
    OSError
        If it cannot be started.
    """
    with subprocess.Popen(
        command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", cwd=cwd, env=env
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=time_limit_s)
        finally:
            # A no-op once the command has exited: this ends it only at its limit, or when something else (a stop
            # signal's SystemExit, Ctrl+C) leaves the wait early.
            _end_process(process, stop_grace_s)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


def _end_process(process: subprocess.Popen[str], stop_grace_s: float) -> None:
    """End a process that is still running with SIGTERM, then SIGKILL after the grace period, and reap it.

    Parameters
    ----------
    process
        The process; one that has already exited is left as it is.
    stop_grace_s
        How long it has to exit after SIGTERM before it is sent SIGKILL.
    """
    if process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=stop_grace_s)
    except subprocess.TimeoutExpired:
        pass  # SIGKILL follows, below
    finally:
        # Also reached when a second stop signal cuts the grace period short: the process is never left running.
        if process.poll() is None:
            process.kill()
            process.wait()
