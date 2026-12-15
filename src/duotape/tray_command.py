"""``duotape tray``: start the tray resident in its own unit and say where duotape is; also the launcher's start."""

from __future__ import annotations

import logging
from enum import Enum, auto
from typing import TYPE_CHECKING

from duotape.config import xdg_data_home
from duotape.fs_utils import PRIVATE_FILE_MODE, ensure_private_dir
from duotape.session_state import clock_time_of, read_status
from duotape.systemd_units import (
    RESIDENT_RUNNING_STATES,
    SESSION_PRESENT_STATES,
    SESSION_UNIT,
    TRAY_UNIT,
    UnitError,
    tray_unit_properties,
)
from duotape.tray_resident import NO_TRAY_BODY, NO_TRAY_SUMMARY

if TYPE_CHECKING:
    from pathlib import Path

    from duotape.cli_dependencies import CliDependencies

LOGGER = logging.getLogger(__name__)
TRAY_INTRODUCED_MARKER_PATH = ("duotape", "tray-introduced")  # under $XDG_DATA_HOME
RESIDENT_DESCRIPTION = "duotape tray"
IDLE_NOTICE_SUMMARY = "duotape is in the tray"
IDLE_NOTICE_BODY = "Click its icon to start a recording."
RECORDING_NOTICE_SUMMARY = "duotape is recording"
RECORDING_NOTICE_BODY = "Stop it from its red icon or your key."


class ResidentStart(Enum):
    """What ``ensure_resident_running`` found."""

    WAS_RUNNING = auto()
    JUST_STARTED = auto()


def tray_introduced_marker_file() -> Path:
    """Return the empty file whose presence says the first-launch notice was already shown."""
    return xdg_data_home().joinpath(*TRAY_INTRODUCED_MARKER_PATH)


def ensure_resident_running(dependencies: CliDependencies) -> ResidentStart:
    """Start the resident's unit unless it is running.

    Two launches at once start one resident: the one that loses the race gets systemd's refusal, reads the state
    again and finds the resident running. (A resident that has just quit, still "deactivating", lands in the error.)

    Returns
    -------
    ResidentStart
        Whether the resident was already running or this call started it.

    Raises
    ------
    UnitError
        If the unit could not be started and is not running.
    """
    if dependencies.unit_state(TRAY_UNIT) in RESIDENT_RUNNING_STATES:
        return ResidentStart.WAS_RUNNING
    launcher = dependencies.find_launcher()
    try:
        dependencies.start_unit(
            TRAY_UNIT,
            [str(launcher), "_tray"],
            properties=tray_unit_properties(),
            environment=dependencies.environment,
            description=RESIDENT_DESCRIPTION,
        )
    except UnitError:
        if dependencies.unit_state(TRAY_UNIT) in RESIDENT_RUNNING_STATES:
            return ResidentStart.WAS_RUNNING
        raise
    return ResidentStart.JUST_STARTED


def start_resident_if_absent(dependencies: CliDependencies) -> None:
    """Start the resident unless it runs, with no notice; a failure is only logged (the recording is not affected)."""
    try:
        ensure_resident_running(dependencies)
    except UnitError as err:
        LOGGER.warning("could not start the tray: %s", err)


def launch_tray(dependencies: CliDependencies) -> int:
    """Start the resident if needed and say where duotape is when that is news, or that it needs a tray.

    Returns
    -------
    int
        0 when the resident runs afterwards.

    Raises
    ------
    UnitError
        If the resident could not be started (the command line turns it into an error notification).
    """
    marker_file = dependencies.tray_introduced_marker_file
    resident_start = ensure_resident_running(dependencies)
    is_first_launch = not marker_file.exists()
    is_recording = dependencies.unit_state(SESSION_UNIT) in SESSION_PRESENT_STATES
    launch_notice = _launch_notice(
        dependencies, resident_start, is_first_launch=is_first_launch, is_recording=is_recording
    )
    if launch_notice is not None:
        summary, body = launch_notice
        # Replaces the previous launch's notice. Never the red icon: this notice outlives a recording in the
        # notification list, and nothing else is red.
        dependencies.notify_replacing(dependencies.paths.launch_notice_id_file, summary, body)
    if is_first_launch:
        _remember_first_launch(marker_file)
    return 0


def _launch_notice(
    dependencies: CliDependencies, resident_start: ResidentStart, *, is_first_launch: bool, is_recording: bool
) -> tuple[str, str] | None:
    """Return the launch notice's summary and body, or None when this launch shows none.

    Parameters
    ----------
    dependencies
        The command line's dependencies; the tray is asked about only when nothing records.
    resident_start
        Whether the resident was running already or this launch started it.
    is_first_launch
        Whether the first-launch notice has never been shown.
    is_recording
        Whether the session unit is starting, running or stopping.
    """
    if is_recording:
        # The resident starts hidden during a recording, so no icon appears and the notice is all there is.
        return _recording_notice_text(dependencies), RECORDING_NOTICE_BODY
    is_just_started = resident_start is ResidentStart.JUST_STARTED
    if dependencies.read_tray_host_presence() is False:
        # Without a tray, a resident just started says so itself once its wait for a tray ends, with a button to
        # start a recording. One already running has said it, or never will (it started hidden for a recording), so
        # the launch says it, without a button: the command line exits, and could not serve one.
        return None if is_just_started else (NO_TRAY_SUMMARY, NO_TRAY_BODY)
    # A resident that was just started is silent on a later launch, as its icon appearing is the feedback. A tray that
    # cannot be asked about counts as there.
    if is_just_started and not is_first_launch:
        return None
    return IDLE_NOTICE_SUMMARY, IDLE_NOTICE_BODY


def _recording_notice_text(dependencies: CliDependencies) -> str:
    """Return "duotape is recording, since 09:36"; without the time when it cannot be read."""
    status = read_status(dependencies.paths.status_file)
    clock_time = clock_time_of(status.started_at) if status is not None else None
    return f"{RECORDING_NOTICE_SUMMARY}, since {clock_time}" if clock_time else RECORDING_NOTICE_SUMMARY


def _remember_first_launch(marker_file: Path) -> None:
    """Write the marker; a failure is logged, and the launch still succeeds."""
    try:
        ensure_private_dir(marker_file.parent)
        marker_file.touch(mode=PRIVATE_FILE_MODE)
    except OSError as err:
        LOGGER.warning("could not remember that duotape introduced itself in %s: %s", marker_file, err)
