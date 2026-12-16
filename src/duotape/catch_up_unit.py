"""How the catch-up's unit is started: the command it runs, the ``systemd-run`` argv a caller spawns, and its start.

The catch-up itself is ``catch_up.py``. The module needs no PyGObject.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path

from duotape.job_units import start_job_unit
from duotape.systemd_units import (
    CATCH_UP_UNIT,
    UnitStarter,
    build_systemd_run_command,
    catch_up_unit_properties,
    is_unit_loaded,
    start_transient_unit,
)

__all__ = [
    "CATCH_UP_COMMAND",
    "CATCH_UP_DESCRIPTION",
    "build_catch_up_run_command",
    "catch_up_command",
    "start_catch_up_unit",
]

# The `duotape.catch_up` logger, not this module's own: it is passed to `start_job_unit`, so the "already runs" line
# keeps the logger name it had before the catch-up's launch moved here.
LOGGER = logging.getLogger("duotape.catch_up")

# The hidden command the catch-up's unit runs.
CATCH_UP_COMMAND = "_catch-up"
CATCH_UP_DESCRIPTION = "duotape catch-up"
# Ends the log line when the catch-up's unit already runs.
CATCH_UP_ALREADY_RUNNING_NOTE = "it does the work"


def catch_up_command(launcher: Path) -> list[str]:
    """Return the command the catch-up's unit runs: the launcher's hidden command, with no path of a meeting.

    Parameters
    ----------
    launcher
        The ``duotape`` launcher.
    """
    return [str(launcher), CATCH_UP_COMMAND]


def build_catch_up_run_command(launcher: Path, environment: Mapping[str, str]) -> list[str]:
    """Return the ``systemd-run`` argv that starts the catch-up in its unit, for a caller that spawns it itself.

    Parameters
    ----------
    launcher
        The ``duotape`` launcher the unit runs.
    environment
        The caller's environment; the variables a unit is given are passed on.
    """
    return build_systemd_run_command(
        CATCH_UP_UNIT,
        catch_up_command(launcher),
        properties=catch_up_unit_properties(),
        environment=environment,
        description=CATCH_UP_DESCRIPTION,
    )


def start_catch_up_unit(
    launcher: Path,
    environment: Mapping[str, str],
    *,
    start_unit: UnitStarter = start_transient_unit,
    is_unit_loaded: Callable[[str], bool] = is_unit_loaded,
) -> None:
    """Start the catch-up in its unit and return once systemd has started it; one that runs already does the work.

    Parameters
    ----------
    launcher
        The ``duotape`` launcher the unit runs.
    environment
        The variables the unit is given.
    start_unit
        Starts a transient unit; replaced in tests.
    is_unit_loaded
        Whether systemd holds a unit, asked after a refusal; replaced in tests.

    Raises
    ------
    UnitError
        If systemd refuses the unit and no catch-up runs.
    OSError
        If ``systemd-run`` cannot run.
    """
    start_job_unit(
        CATCH_UP_UNIT,
        catch_up_command(launcher),
        properties=catch_up_unit_properties(),
        environment=environment,
        description=CATCH_UP_DESCRIPTION,
        start_unit=start_unit,
        is_unit_loaded=is_unit_loaded,
        logger=LOGGER,
        already_running_note=CATCH_UP_ALREADY_RUNNING_NOTE,
    )
