"""``doctor``'s two tray lines: whether the tray app runs, and whether the launcher entry still starts a recording."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from duotape.config import xdg_data_home
from duotape.desktop_exec import main_exec_value, split_exec_arguments
from duotape.doctor_report import CheckLevel, DoctorCheck
from duotape.systemd_units import RESIDENT_RUNNING_STATES, TRAY_UNIT, UnitError, unit_active_state

LAUNCHER_ENTRY_RELATIVE_PATH = Path("applications") / "duotape.desktop"
DEFAULT_DATA_DIRS = "/usr/local/share:/usr/share"
OLD_CLICK_ARGUMENT = "toggle"
SYSTEM_PACKAGE_PREFIX = "/usr/"
TRAY_RUNNING_MESSAGE = "tray app: running"
TRAY_NOT_RUNNING_MESSAGE = "tray app: not running; open duotape from the app grid to start it"
RERUN_INSTALL_REMEDY = "run duotape install-desktop again"
UPDATE_PACKAGE_REMEDY = "update the duotape package"


@dataclass(frozen=True)
class LauncherEntry:
    """The launcher entry in effect: where it is, and its main ``Exec`` as written."""

    path: Path
    exec_value: str


def find_launcher_entry() -> LauncherEntry | None:
    """Return the launcher entry in effect; None when there is none, or it is unreadable or has no main ``Exec``.

    The entry in effect is the first ``applications/duotape.desktop`` in ``$XDG_DATA_HOME``, then in each of
    ``$XDG_DATA_DIRS`` (``/usr/local/share:/usr/share`` when it is unset).
    """
    data_dirs = [part for part in (os.environ.get("XDG_DATA_DIRS") or DEFAULT_DATA_DIRS).split(":") if part]
    for share_dir in (xdg_data_home(), *(Path(data_dir) for data_dir in data_dirs)):
        entry_path = share_dir / LAUNCHER_ENTRY_RELATIVE_PATH
        # os.path.isfile answers False for a folder that cannot be searched; Path.is_file raised on Python 3.11-3.13.
        if not os.path.isfile(entry_path):
            continue
        # The first entry found is the one in effect, even when it cannot be read: a later one is shadowed.
        try:
            entry_text = entry_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            return None
        exec_value = main_exec_value(entry_text)
        return LauncherEntry(entry_path, exec_value) if exec_value else None
    return None


def read_tray_unit_state() -> str:
    """Return the tray app's unit state; ``inactive`` when systemd cannot be asked (another line checks systemd)."""
    try:
        return unit_active_state(TRAY_UNIT)
    except UnitError:
        return "inactive"


def check_tray_app(unit_state: str) -> DoctorCheck:
    """Say whether the tray app runs; both answers are fine."""
    is_running = unit_state in RESIDENT_RUNNING_STATES
    return DoctorCheck(CheckLevel.OK, TRAY_RUNNING_MESSAGE if is_running else TRAY_NOT_RUNNING_MESSAGE)


def check_launcher_entry(entry: LauncherEntry | None) -> list[DoctorCheck]:
    """Warn when the entry in effect still starts a recording on a click; say nothing otherwise."""
    if entry is None:
        return []
    exec_argv = split_exec_arguments(entry.exec_value)
    if not exec_argv or exec_argv[-1] != OLD_CLICK_ARGUMENT:
        return []
    is_from_package = str(entry.path).startswith(SYSTEM_PACKAGE_PREFIX)
    remedy = UPDATE_PACKAGE_REMEDY if is_from_package else RERUN_INSTALL_REMEDY
    return [DoctorCheck(CheckLevel.WARN, f"launcher entry: {entry.path} still starts a recording on a click; {remedy}")]
