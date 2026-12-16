"""How a background job's unit is started: once per job, with its job file deleted whenever no unit will read it.

The transcription, the listening copy and the catch-up each run in a transient unit of their own. A unit of the
job's name that is loaded already does the job, so systemd's refusal to start a second one is not an error. A job
file (``job_files.py``) is written before its unit starts; when the unit does not start, nothing else would delete
it. The catch-up has no job file. The module needs no PyGObject.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path

from duotape.job_files import discard_private_job
from duotape.systemd_units import UnitError, UnitStarter, is_refused_unit_running

__all__ = ["start_job_unit"]


def start_job_unit(
    unit: str,
    command: Sequence[str],
    *,
    properties: Sequence[str],
    environment: Mapping[str, str],
    description: str,
    start_unit: UnitStarter,
    is_unit_loaded: Callable[[str], bool],
    logger: logging.Logger,
    already_running_note: str,
    job_file: Path | None = None,
) -> bool:
    """Start a job's unit; when systemd refuses it because a unit of its name is loaded, that unit does the job.

    Parameters
    ----------
    unit
        The unit's name, which says which job it runs.
    command
        The command the unit runs.
    properties
        The unit's systemd properties.
    environment
        The variables the unit is given.
    description
        The unit's description.
    start_unit
        Starts a transient unit.
    is_unit_loaded
        Whether systemd holds a unit, asked after a refusal.
    logger
        The launcher's own logger, which journals a refusal while the job runs.
    already_running_note
        What the journal says after "<unit> already runs; " when a unit of the name is loaded.
    job_file
        The job file the unit reads, deleted whenever the unit does not start; None for a job without one.

    Returns
    -------
    bool
        True when the unit was started; False when a unit of its name was loaded already, so nothing was.

    Raises
    ------
    UnitError
        If the unit cannot start and no unit of its name is loaded.
    OSError
        If systemd-run cannot be run (it is not executable, or the fork fails).

    Whatever stops the unit from starting, its job file is deleted before the error is raised or the call returns;
    a deletion that fails is logged as a warning, and the error that stopped the start is still the one raised.
    """
    try:
        start_unit(unit, command, properties=properties, environment=environment, description=description)
    except UnitError:
        # A refusal, a missing systemd-run, or a systemd-run that did not answer in time. After a refusal or a missing
        # systemd-run no unit reads this job file, if the job has one (one already running has its own); after a
        # timeout a unit may have started, and it will find no job.
        _discard_unread_job(job_file)
        if is_refused_unit_running(unit, is_unit_loaded):
            logger.info("%s already runs; %s", unit, already_running_note)
            return False
        raise
    except BaseException:
        # Whatever stopped the unit from starting (a systemd-run that cannot be executed, a failed fork, an interrupt),
        # no unit will read the job; it is re-raised.
        _discard_unread_job(job_file)
        raise
    return True


def _discard_unread_job(job_file: Path | None) -> None:
    """Delete the job file of a unit that did not start, if the job has one.

    Parameters
    ----------
    job_file
        The job file, or None for a job without one.
    """
    if job_file is not None:
        discard_private_job(job_file)
