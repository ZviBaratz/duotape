"""The files duotape ships beside its code: icons, the launcher entry's template, the GNOME helper, the OBS script.

They are found next to this module, inside the installed package. The tray needs a real folder to name in its
``IconThemePath``, and duotape is never run from a zip archive, so a plain path serves every caller.
"""

from __future__ import annotations

from pathlib import Path

PACKAGE_DATA_DIR = Path(__file__).resolve().parent / "data"
ICONS_DIR = PACKAGE_DATA_DIR / "icons"
# The application icon: the launcher, and notifications that show no recording state, such as "Saved".
ICON_APP = "duotape"
# The tray's and the notifications' states. Only the two recording states are red: red means the room is recorded.
ICON_RECORDING = "duotape-recording"
# Still recording, with something that needs your attention: the recording's red, with a yellow badge.
ICON_RECORDING_WARNING = "duotape-recording-warning"
# Not recording and nothing under way: the hollow halves.
ICON_IDLE = "duotape-idle"
# Work is under way after the recording: the hollow halves with a slate badge of three dots.
ICON_WORKING = "duotape-working"
# A problem after the stop: no red, with a yellow badge.
ICON_WARNING = "duotape-warning"
ICON_NAMES = (ICON_APP, ICON_RECORDING, ICON_RECORDING_WARNING, ICON_WORKING, ICON_IDLE, ICON_WARNING)
# Icons an earlier version installed and this one no longer ships; uninstalling still removes them.
RETIRED_ICON_NAMES = ("duotape-saving",)
ICON_FILE_SUFFIX = ".svg"
DESKTOP_ENTRY_TEMPLATE = PACKAGE_DATA_DIR / "duotape.desktop.in"
GNOME_SHORTCUT_SCRIPT = PACKAGE_DATA_DIR / "gnome-shortcut.sh"
OBS_CONTROL_SCRIPT = PACKAGE_DATA_DIR / "duotape-control.lua"


def icon_file(icon_name: str) -> Path:
    """Return the packaged file of one of ``ICON_NAMES``, e.g. ``data/icons/duotape-recording.svg``."""
    return ICONS_DIR / f"{icon_name}{ICON_FILE_SUFFIX}"
