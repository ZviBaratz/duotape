"""The tray icon's menu, as plain data in the ``com.canonical.dbusmenu`` layout shape (``tray.py`` sends it)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

from duotape.session_state import describe_mode

ROOT_ITEM_ID = 0
STATUS_ITEM_ID = 1
STOP_AND_SAVE_ITEM_ID = 2
STOP_WITHOUT_TRANSCRIPT_ITEM_ID = 3
FOLDER_SEPARATOR_ITEM_ID = 4
OPEN_FOLDER_ITEM_ID = 5
STATUS_SEPARATOR_ITEM_ID = 6
DISCARD_SEPARATOR_ITEM_ID = 7
DISCARD_ITEM_ID = 8
# The idle menu, shown by the resident when no session runs.
START_CONFIGURED_ITEM_ID = 20
START_OTHER_ITEM_ID = 21
IDLE_SEPARATOR_ITEM_ID = 22
OPEN_LAST_RECORDING_ITEM_ID = 23
OPEN_RECORDINGS_ITEM_ID = 24
QUIT_SEPARATOR_ITEM_ID = 25
QUIT_ITEM_ID = 26
# One disabled line per active warning takes the ids from here up, so the fixed ids above never move.
FIRST_WARNING_ITEM_ID = 100
# The label of the stop that keeps the recording, on the menu item and on every notification button that stops.
STOP_AND_SAVE_LABEL = "Stop and save"
OPEN_FOLDER_LABEL = "Open this meeting's folder"
DISCARD_LABEL = "Discard recording…"
OPEN_LAST_RECORDING_LABEL = "Open the last recording"
OPEN_RECORDINGS_LABEL = "Open recordings folder"
QUIT_LABEL = "Quit duotape"
WARNING_LINE_PREFIX = "⚠ "
STANDARD_ITEM_TYPE = "standard"
SEPARATOR_ITEM_TYPE = "separator"

MenuProperties = dict[str, object]
MenuNode = tuple[int, MenuProperties, list]


@dataclass(frozen=True)
class MenuItem:
    """One entry of the tray menu."""

    item_id: int
    label: str
    enabled: bool = True
    item_type: str = STANDARD_ITEM_TYPE


def recording_menu(status_line: str, warning_lines: Sequence[str] = (), *, can_discard: bool = False) -> list[MenuItem]:
    """Return the menu shown while recording.

    Parameters
    ----------
    status_line
        The time recorded and the mode, shown disabled at the top.
    warning_lines
        One summary per active warning; each is shown disabled under the status line, after a warning sign.
    can_discard
        Whether to offer "Discard recording…". It needs a notification server with buttons, because the question
        "Discard this recording?" is asked there; without buttons there is no way to confirm.

    Returns
    -------
    list[MenuItem]
        The status line, the warning lines, a separator, the two stop actions, a separator and the folder shortcut;
        with ``can_discard``, then a separator and the discard item.
    """
    warning_items = [
        MenuItem(FIRST_WARNING_ITEM_ID + position, f"{WARNING_LINE_PREFIX}{line}", enabled=False)
        for position, line in enumerate(warning_lines)
    ]
    discard_items = (
        [
            MenuItem(DISCARD_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
            MenuItem(DISCARD_ITEM_ID, DISCARD_LABEL),
        ]
        if can_discard
        else []
    )
    return [
        MenuItem(STATUS_ITEM_ID, status_line, enabled=False),
        *warning_items,
        MenuItem(STATUS_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        MenuItem(STOP_AND_SAVE_ITEM_ID, STOP_AND_SAVE_LABEL),
        MenuItem(STOP_WITHOUT_TRANSCRIPT_ITEM_ID, "Stop without transcript"),
        MenuItem(FOLDER_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        MenuItem(OPEN_FOLDER_ITEM_ID, OPEN_FOLDER_LABEL),
        *discard_items,
    ]


def stopping_menu(status_line: str) -> list[MenuItem]:
    """Return the menu shown once a stop has begun, when the stop actions would change nothing.

    Parameters
    ----------
    status_line
        What is under way, such as "Saving…", shown disabled at the top.

    Returns
    -------
    list[MenuItem]
        The status line, a separator and the folder shortcut.
    """
    return [
        MenuItem(STATUS_ITEM_ID, status_line, enabled=False),
        MenuItem(STATUS_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        MenuItem(OPEN_FOLDER_ITEM_ID, OPEN_FOLDER_LABEL),
    ]


def start_label(mode: str) -> str:
    """Return the label of the menu item that starts a recording in ``mode``, e.g. "Start recording (audio only)"."""
    return f"Start recording ({describe_mode(mode)})"


def idle_menu(status_line: str, start_modes: Sequence[str], *, has_last_recording: bool) -> list[MenuItem]:
    """Return the menu the resident shows while no recording runs.

    Parameters
    ----------
    status_line
        What the resident is showing, such as "Not recording", shown disabled at the top.
    start_modes
        The modes to offer a start for, the configured one first; at most two are shown.
    has_last_recording
        Whether there is a recording to open; without one "Open the last recording" is left out.

    Returns
    -------
    list[MenuItem]
        The status line, a separator, one or two start items, a separator, "Open the last recording" when there is
        one, "Open recordings folder", a separator and "Quit duotape".
    """
    start_item_ids = (START_CONFIGURED_ITEM_ID, START_OTHER_ITEM_ID)
    start_items = [
        MenuItem(item_id, start_label(mode)) for item_id, mode in zip(start_item_ids, start_modes, strict=False)
    ]
    last_recording_items = (
        [MenuItem(OPEN_LAST_RECORDING_ITEM_ID, OPEN_LAST_RECORDING_LABEL)] if has_last_recording else []
    )
    return [
        MenuItem(STATUS_ITEM_ID, status_line, enabled=False),
        MenuItem(STATUS_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        *start_items,
        MenuItem(IDLE_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        *last_recording_items,
        MenuItem(OPEN_RECORDINGS_ITEM_ID, OPEN_RECORDINGS_LABEL),
        MenuItem(QUIT_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        MenuItem(QUIT_ITEM_ID, QUIT_LABEL),
    ]


def item_properties(item: MenuItem) -> MenuProperties:
    """Return an item's dbusmenu properties (a separator carries only its type)."""
    if item.item_type == SEPARATOR_ITEM_TYPE:
        return {"type": SEPARATOR_ITEM_TYPE, "visible": True}
    return {"label": item.label, "enabled": item.enabled, "visible": True}


def build_layout(items: Sequence[MenuItem], revision: int) -> tuple[int, MenuNode]:
    """Return ``(revision, (0, root properties, [child, …]))``, the answer to dbusmenu's ``GetLayout``."""
    children: list[MenuNode] = [(item.item_id, item_properties(item), []) for item in items]
    root: MenuNode = (ROOT_ITEM_ID, {"children-display": "submenu"}, children)
    return revision, root
