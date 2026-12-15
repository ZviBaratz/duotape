"""The steps the job units share: a stop signal that exits, and counting, clearing or settling the job's mark.

The transcription and listening-copy units both turn their stop signal into an exit (``stop_signal_exits``), count an
attempt on their mark in the meeting folder as they begin (``due_work.py``), remove it once their output is written or
their failure reported, and settle it after a stop. A mark must never cost the job it marks, so a failure to count or
remove one is only logged.
"""

from __future__ import annotations

import contextlib
import logging
import signal
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

from duotape.cli_dependencies import CliDependencies
from duotape.due_work import DueKind, clear_due_mark, count_attempt
from duotape.systemd_units import ManagerStopState

# The `duotape` logger, not this module's own: these lines logged as `duotape` before they moved out of cli.py.
LOGGER = logging.getLogger("duotape")
# The same convention for a command ended by SIGTERM, which is how systemd stops a unit.
TERMINATED_EXIT_CODE = 128 + signal.SIGTERM


def count_an_attempt(recording: Path, kind: DueKind) -> None:
    """Count an attempt on a job's mark as the job begins its work; a mark that cannot be counted is only logged.

    A mark must never cost the job it marks, so no failure here reaches the job.

    Parameters
    ----------
    recording
        The recording the job works on; its meeting folder holds the mark.
    kind
        Which job's mark.
    """
    try:
        count_attempt(recording.parent, kind)
    except OSError as err:
        # The reason only: the error's own text names the meeting folder.
        LOGGER.warning("cannot count an attempt on the %s mark: %s", kind, err.strerror)
    except Exception:  # noqa: BLE001  (fault isolation: a mark must never cost the job it marks)
        LOGGER.exception("cannot count an attempt on the %s mark", kind)


def clear_the_due_mark(recording: Path, kind: DueKind) -> None:
    """Remove a job's mark once its output is written or its failure reported; a failure to remove it is only logged.

    A mark must never cost the job it marks, so no failure here reaches the job.

    Parameters
    ----------
    recording
        The recording the job worked on; its meeting folder holds the mark.
    kind
        Which job's mark.
    """
    try:
        clear_due_mark(recording.parent, kind)
    except OSError as err:
        # The reason only: the error's own text names the meeting folder.
        LOGGER.warning("cannot remove the %s mark: %s", kind, err.strerror)
    except Exception:  # noqa: BLE001  (fault isolation: a mark must never cost the job it marks)
        LOGGER.exception("cannot remove the %s mark", kind)


def settle_the_mark_after_a_stop(recording: Path, kind: DueKind, dependencies: CliDependencies) -> None:
    """Keep a stopped job's mark when a systemd manager stops, and remove it when the job was stopped by hand.

    Every stop is SIGTERM. A logout or a power-off stops the job with the rest of the user's units, and the catch-up
    of missed work starts it again at the next start. ``systemctl --user stop`` meant it: its mark is removed, as
    after a reported failure, and nothing is shown, as for any stop. When the managers cannot tell, the mark stays:
    work owed is worth more than a job stopped by hand coming back once. A power-off leaves the job a few seconds; one
    killed before the managers answer keeps its mark too.

    Parameters
    ----------
    recording
        The recording the job worked on; its meeting folder holds the mark.
    kind
        Which job's mark.
    dependencies
        Whether a systemd manager is stopping.
    """
    manager_stop_state = dependencies.read_manager_stop_state()
    if manager_stop_state is ManagerStopState.NOT_STOPPING:
        LOGGER.info("the %s job was stopped by hand: its mark is removed, and it is not started again", kind)
        clear_the_due_mark(recording, kind)
    elif manager_stop_state is ManagerStopState.STOPPING:
        LOGGER.info("a systemd manager is stopping: the %s job's mark stays, to be started again", kind)
    else:
        LOGGER.info("cannot tell why the %s job was stopped: its mark stays, to be started again", kind)


class StopSignalExit(SystemExit):
    """The exit a job's stop signal becomes (``stop_signal_exits``), told apart from any other exit."""


def exit_on_stop_signal(_signal_number: int, _frame: object) -> NoReturn:
    """Turn the unit's stop signal into an exit, so the cleanup on the way out runs; Python's default skips it."""
    raise StopSignalExit(TERMINATED_EXIT_CODE)


@contextlib.contextmanager
def stop_signal_exits() -> Iterator[None]:
    """Make SIGTERM raise ``SystemExit`` inside the block, and put the previous handler back after it.

    systemd stops a unit with SIGTERM, at logout and shutdown among other times. By default the signal ends the
    process at once and leaves a half-written file behind. As ``SystemExit`` it passes ``except Exception`` but runs
    every ``finally`` and ``except BaseException`` cleanup. The handler is kept to the block, so it never fires in
    code that does not expect it.
    """
    previous_handler = signal.signal(signal.SIGTERM, exit_on_stop_signal)
    try:
        yield
    finally:
        # None means the previous handler was not set from Python; the default is the closest one to put back.
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous_handler is None else previous_handler)
