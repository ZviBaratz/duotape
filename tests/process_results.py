"""Stand-ins for ``subprocess.run``: a program that exits with a given result, or one that cannot be run at all."""

from __future__ import annotations

import subprocess
from collections.abc import Callable

ProgramRunner = Callable[..., subprocess.CompletedProcess[str]]


def fails_with(error: Exception) -> ProgramRunner:
    """Return a ``run`` that raises ``error``, as when the program is missing or cannot start.

    Parameters
    ----------
    error
        What every call raises.

    Returns
    -------
    ProgramRunner
        The stand-in for ``subprocess.run``.
    """

    def run(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
        raise error

    return run


def exits_with(returncode: int, stdout: str) -> ProgramRunner:
    """Return a ``run`` whose program exits with ``returncode`` after printing ``stdout``, and nothing on stderr.

    Parameters
    ----------
    returncode
        The program's exit status.
    stdout
        What the program prints.

    Returns
    -------
    ProgramRunner
        The stand-in for ``subprocess.run``.
    """

    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, returncode, stdout=stdout, stderr="")

    return run
