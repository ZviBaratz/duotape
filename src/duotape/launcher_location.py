"""Find the ``duotape`` command that systemd units, the launcher entry and the GNOME shortcut run.

The command is whatever started duotape: ``bin/duotape`` in a checkout, the entry point pipx or a distribution
package installs, or a link to one. When duotape runs as ``python -m duotape``, the command next to the interpreter
belongs to the same installation, so it comes before the one on ``PATH``.
"""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path

LAUNCHER_NAME = "duotape"
LAUNCHER_NOT_FOUND_MESSAGE = (
    "cannot find the duotape command that systemd and the desktop would run; run duotape through its duotape command"
)


class LauncherNotFoundError(RuntimeError):
    """Raised when no ``duotape`` executable is found: not as the running program, beside Python, or on PATH."""


def _is_launcher(candidate: Path) -> bool:
    return candidate.name == LAUNCHER_NAME and candidate.is_file() and os.access(candidate, os.X_OK)


def find_launcher(argv0: str, executable: str, which: Callable[[str], str | None]) -> Path:
    """Return the absolute path of the ``duotape`` command to run.

    Parameters
    ----------
    argv0
        The running program, as ``sys.argv[0]`` gives it. A relative path is made absolute; a symbolic link is kept,
        so that ``~/.local/bin/duotape`` stays valid when pipx recreates the environment behind it.
    executable
        The running interpreter, as ``sys.executable`` gives it. It is not resolved: a virtual environment's
        ``python`` links to the system's, and the ``duotape`` beside the link is the one that belongs to it.
    which
        Looks a command up on ``PATH`` (``shutil.which``).

    Returns
    -------
    Path
        The first ``duotape`` executable among ``argv0``, the one next to ``executable``, and the one on ``PATH``.

    Raises
    ------
    LauncherNotFoundError
        If none of the three is a ``duotape`` executable.
    """
    candidates = [Path(argv0).absolute(), Path(executable).absolute().parent / LAUNCHER_NAME]
    on_path = which(LAUNCHER_NAME)
    if on_path is not None:
        candidates.append(Path(on_path).absolute())
    for candidate in candidates:
        if _is_launcher(candidate):
            return candidate
    raise LauncherNotFoundError(LAUNCHER_NOT_FOUND_MESSAGE)


def launcher_path() -> Path:
    """Return the ``duotape`` command of the running installation (see ``find_launcher``)."""
    return find_launcher(sys.argv[0], sys.executable, shutil.which)
