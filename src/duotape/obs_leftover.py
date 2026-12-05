"""The OBS an earlier recording left open in duotape's unit, closed before the next start launches a fresh one.

An earlier session can leave its OBS open: its supervisor was stopped by force (systemd's stop timeout) before it
closed OBS, or OBS ignored the close (a hidden OBS 32.1 ignores SIGINT while its tray icon is up, and its window could
not be shown). OBS then holds the microphone, and every later video start would go audio-only with "OBS is already
open". systemd gives up on such a unit's stop (it never sends SIGKILL), so the unit reads "deactivating", then
"failed", while OBS still runs in its cgroup. That OBS is therefore found by its cgroup, not by the unit's state, and
closed as its close button does, with SIGINT. Its control script's report may be stale, so SIGINT is tried first
whatever the report says: an OBS whose hidden window the script prepared closes at once, with nothing shown. One still
open a few seconds later has its window shown from the tray menu, then is sent SIGINT again.

A locked screen is not such a case. GNOME turns its tray off while the screen is locked, and SIGINT then closes a
hidden OBS at once (live check, 2026-11-26).

An OBS the user opened themselves runs in a unit of its own, and is never touched; nor is any other user's OBS, even
one their own duotape runs in a unit of the same name.
"""

from __future__ import annotations

import logging
import os
import signal
from collections.abc import Callable
from pathlib import Path

from duotape.fs_utils import is_owned_by_current_user
from duotape.obs_installation import PROC_DIR, find_obs_process_ids
from duotape.obs_tray_window import show_obs_process_window
from duotape.systemd_units import OBS_UNIT, UnitError, is_unit_loaded

LOGGER = logging.getLogger(__name__)

PROCESS_CGROUP_FILE = "cgroup"
# The line of a process's cgroup file for cgroup v2's single hierarchy, which systemd places every unit in.
UNIFIED_HIERARCHY_PREFIX = "0::"
UNIT_FILE_SUFFIX = ".service"


def read_process_unit(process_id: int, proc_dir: Path = PROC_DIR) -> str | None:
    """Return the name of the systemd unit a process runs in, such as ``duotape-obs.service``.

    Returns
    -------
    str | None
        The last part of the process's cgroup v2 path, or None when the process has exited or has no such path.
    """
    try:
        cgroup_text = (proc_dir / str(process_id) / PROCESS_CGROUP_FILE).read_text(encoding="utf-8")
    except OSError:
        return None
    for line in cgroup_text.splitlines():
        if line.startswith(UNIFIED_HIERARCHY_PREFIX):
            return Path(line.removeprefix(UNIFIED_HIERARCHY_PREFIX)).name or None
    return None


def _is_own_process(process_id: int, proc_dir: Path) -> bool:
    """Return whether this process's user owns the process; False when it has exited."""
    try:
        return is_owned_by_current_user(proc_dir / str(process_id))
    except OSError:
        return False


def find_leftover_obs(unit: str = OBS_UNIT, proc_dir: Path = PROC_DIR) -> list[int]:
    """Return the process IDs of this user's OBS running in duotape's unit."""
    unit_file_name = f"{unit}{UNIT_FILE_SUFFIX}"
    return [
        process_id
        for process_id in find_obs_process_ids(proc_dir)
        if _is_own_process(process_id, proc_dir) and read_process_unit(process_id, proc_dir) == unit_file_name
    ]


def _is_obs_unit_loaded() -> bool:
    """Return whether systemd still holds duotape's OBS unit; a failed query reads as "still held"."""
    try:
        return is_unit_loaded(OBS_UNIT)
    except UnitError as err:
        LOGGER.warning("could not ask whether the OBS unit is gone: %s", err)
        return True


class LeftoverObs:
    """Closes the OBS that an earlier recording left open in duotape's unit, and waits until its unit is gone.

    Parameters
    ----------
    clock, sleep
        A monotonic clock, and a sleep that keeps the main loop served.
    exit_timeout_s
        How long OBS may take to exit, and its unit to be unloaded, after the first stop signal.
    hidden_exit_timeout_s
        How long OBS is given to exit on SIGINT with its window hidden, before its window is shown.
    window_settle_s
        Time for a window shown from the tray to appear before OBS is asked to close.
    poll_interval_s
        How often the exit is checked.
    find_process_ids, show_window, send_signal, is_unit_loaded
        The process table, the tray, the signal and systemd (replaced in tests).
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float],
        sleep: Callable[[float], None],
        exit_timeout_s: float,
        hidden_exit_timeout_s: float,
        window_settle_s: float,
        poll_interval_s: float,
        find_process_ids: Callable[[], list[int]] = find_leftover_obs,
        show_window: Callable[[int], bool] = show_obs_process_window,
        send_signal: Callable[[int, int], None] = os.kill,
        is_unit_loaded: Callable[[], bool] = _is_obs_unit_loaded,
    ) -> None:
        self._clock = clock
        self._sleep = sleep
        self._exit_timeout_s = exit_timeout_s
        self._hidden_exit_timeout_s = hidden_exit_timeout_s
        self._window_settle_s = window_settle_s
        self._poll_interval_s = poll_interval_s
        self._find_process_ids = find_process_ids
        self._show_window = show_window
        self._send_signal = send_signal
        self._is_unit_loaded = is_unit_loaded

    def close(self) -> bool:
        """Close every leftover OBS like its close button; return whether none is left and its unit is gone.

        Each gets SIGINT with its window hidden first; one still open ``hidden_exit_timeout_s`` later has its window
        shown, then gets SIGINT again. The wait for the exit ends ``exit_timeout_s`` after the first signal. The unit
        must be gone too, or a new OBS unit of the same name cannot start. OBS is sent SIGINT only, never SIGKILL: a
        killed OBS starts in Safe Mode next time, without the control script.
        """
        process_ids = self._find_process_ids()
        if not process_ids:
            return True
        LOGGER.info("closing the OBS an earlier recording left open (process %s)", process_ids)
        deadline_s = self._clock() + self._exit_timeout_s
        for process_id in process_ids:
            self._send_sigint(process_id)
        hidden_exit_deadline_s = self._clock() + self._hidden_exit_timeout_s
        if self._wait_until_closed(hidden_exit_deadline_s):
            return True
        for process_id in self._find_process_ids():
            # A hidden OBS whose window was not prepared ignores SIGINT; once shown, it closes like the close button.
            if self._show_window(process_id):
                self._sleep(self._window_settle_s)
            self._send_sigint(process_id)
        if self._wait_until_closed(deadline_s):
            return True
        LOGGER.warning("the OBS an earlier recording left open did not exit in %.0f s", self._exit_timeout_s)
        return False

    def _send_sigint(self, process_id: int) -> None:
        """Send one OBS process SIGINT, which it handles like its close button once it can close."""
        try:
            self._send_signal(process_id, signal.SIGINT)
        except (ProcessLookupError, PermissionError) as err:
            # It exited, or its ID now belongs to another user's process; either way it is not ours to close.
            LOGGER.info("process %s was not signalled: %s", process_id, err)

    def _wait_until_closed(self, deadline_s: float) -> bool:
        """Poll until no leftover OBS runs and its unit is gone; return whether that came by the deadline."""
        while self._clock() < deadline_s:
            if not self._find_process_ids() and not self._is_unit_loaded():
                return True
            self._sleep(self._poll_interval_s)
        return False
