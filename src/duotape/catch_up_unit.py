"""How the catch-up's unit is started: the command it runs, the ``systemd-run`` argv a caller spawns, and its start.

The catch-up itself is ``catch_up.py``. The module needs no PyGObject.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from pathlib import Path

from duotape.systemd_units import (
    CATCH_UP_UNIT,
    UnitError,
    UnitStarter,
    build_systemd_run_command,
    catch_up_unit_properties,
    is_refused_unit_running,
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

# The `duotape.catch_up` logger, not this module's own: its line logged as `duotape.catch_up` before it moved here.
LOGGER = logging.getLogger("duotape.catch_up")

# The hidden command the catch-up's unit runs.
CATCH_UP_COMMAND = "_catch-up"
CATCH_UP_DESCRIPTION = "duotape catch-up"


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
    try:
        start_unit(
            CATCH_UP_UNIT,
            catch_up_command(launcher),
            properties=catch_up_unit_properties(),
            environment=environment,
            description=CATCH_UP_DESCRIPTION,
        )
    except UnitError:
        if is_refused_unit_running(CATCH_UP_UNIT, is_unit_loaded):
            LOGGER.info("%s already runs; it does the work", CATCH_UP_UNIT)
            return
        raise
