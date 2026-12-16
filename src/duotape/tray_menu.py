"""The tray icon's menu, as plain data in the ``com.canonical.dbusmenu`` layout shape (``tray.py`` sends it)."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from duotape.recent_recordings import RecentMeeting, meeting_label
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
RECENT_RECORDINGS_ITEM_ID = 27
# One disabled line per active warning takes the ids from here up, so the fixed ids above never move.
FIRST_WARNING_ITEM_ID = 100
# Each meeting in "Recent recordings" takes a block of ids from here up: its own at the block's start, then its
# actions at the offsets below. A meeting keeps its block for as long as the resident runs (``MeetingItemIds``).
FIRST_MEETING_ITEM_ID = 1000
MEETING_ITEM_ID_STEP = 10
PLAY_ITEM_OFFSET = 1
WATCH_VIDEO_ITEM_OFFSET = 2
OPEN_TRANSCRIPT_ITEM_OFFSET = 3
OPEN_MEETING_FOLDER_ITEM_OFFSET = 4
# The label of the stop that keeps the recording, on the menu item and on every notification button that stops.
STOP_AND_SAVE_LABEL = "Stop and save"
STOP_WITHOUT_TRANSCRIPT_LABEL = "Stop without transcript"
OPEN_FOLDER_LABEL = "Open this meeting's folder"
DISCARD_LABEL = "Discard recording…"
OPEN_LAST_RECORDING_LABEL = "Open the last recording"
OPEN_RECORDINGS_LABEL = "Open recordings folder"
QUIT_LABEL = "Quit duotape"
RECENT_RECORDINGS_LABEL = "Recent recordings"
PLAY_LABEL = "Play"
WATCH_VIDEO_LABEL = "Watch the video"
OPEN_TRANSCRIPT_LABEL = "Open the transcript"
OPEN_MEETING_FOLDER_LABEL = "Open folder"
WARNING_LINE_PREFIX = "⚠ "
STANDARD_ITEM_TYPE = "standard"
SEPARATOR_ITEM_TYPE = "separator"
# dbusmenu's mark on an item whose children open as a submenu (the root carries it too).
SUBMENU_CHILDREN_DISPLAY = "submenu"
# dbusmenu's GetLayout recursionDepth for "every level below the parent".
ALL_LEVELS_DEPTH = -1

MenuProperties = dict[str, object]
MenuNode = tuple[int, MenuProperties, list]


@dataclass(frozen=True)
class MenuItem:
    """One entry of the tray menu; one with ``children`` opens them as a submenu."""

    item_id: int
    label: str
    enabled: bool = True
    item_type: str = STANDARD_ITEM_TYPE
    children: tuple[MenuItem, ...] = ()


@dataclass(frozen=True)
class RecentTarget:
    """What a "Recent recordings" item opens: a meeting's file, or its folder."""

    path: Path
    is_folder: bool


@dataclass
class MeetingItemIds:
    """The menu ids of the meetings listed under "Recent recordings", one block per meeting folder.

    A folder keeps its block for the object's life, so a click on a menu built before a newer meeting arrived still
    names the meeting that menu showed.
    """

    _base_ids: dict[Path, int] = field(default_factory=dict)

    def base_id_for(self, folder: Path) -> int:
        """Return ``folder``'s block start: its own id; its actions take the offsets above it."""
        base_id = self._base_ids.get(folder)
        if base_id is None:
            base_id = FIRST_MEETING_ITEM_ID + len(self._base_ids) * MEETING_ITEM_ID_STEP
            self._base_ids[folder] = base_id
        return base_id


def recent_recordings_item(
    meetings: Sequence[RecentMeeting], ids: MeetingItemIds, today: date
) -> tuple[MenuItem | None, dict[int, RecentTarget]]:
    """Return the "Recent recordings" submenu and what each of its items opens.

    Parameters
    ----------
    meetings
        The meetings to list, in menu order (newest first).
    ids
        The ids each meeting folder keeps while the resident runs.
    today
        The current date, for the labels (``meeting_label``).

    Returns
    -------
    tuple[MenuItem | None, dict[int, RecentTarget]]
        The submenu: one item per meeting, each unfolding to "Play", "Watch the video" and "Open the transcript" when
        that file exists, and "Open folder"; and each action's id with what it opens. ``(None, {})`` when there are no
        meetings, so the item is left out rather than served empty.
    """
    meeting_items: list[MenuItem] = []
    targets: dict[int, RecentTarget] = {}
    for meeting in meetings:
        base_id = ids.base_id_for(meeting.folder)
        file_actions = (
            (PLAY_ITEM_OFFSET, PLAY_LABEL, meeting.listening_copy),
            (WATCH_VIDEO_ITEM_OFFSET, WATCH_VIDEO_LABEL, meeting.video),
            (OPEN_TRANSCRIPT_ITEM_OFFSET, OPEN_TRANSCRIPT_LABEL, meeting.transcript),
        )
        actions: list[MenuItem] = []
        for offset, label, file in file_actions:
            if file is not None:
                actions.append(MenuItem(base_id + offset, label))
                targets[base_id + offset] = RecentTarget(file, is_folder=False)
        folder_item_id = base_id + OPEN_MEETING_FOLDER_ITEM_OFFSET
        actions.append(MenuItem(folder_item_id, OPEN_MEETING_FOLDER_LABEL))
        targets[folder_item_id] = RecentTarget(meeting.folder, is_folder=True)
        meeting_items.append(MenuItem(base_id, meeting_label(meeting, today), children=tuple(actions)))
    if not meeting_items:
        return None, {}
    return MenuItem(RECENT_RECORDINGS_ITEM_ID, RECENT_RECORDINGS_LABEL, children=tuple(meeting_items)), targets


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
        MenuItem(STOP_WITHOUT_TRANSCRIPT_ITEM_ID, STOP_WITHOUT_TRANSCRIPT_LABEL),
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


def idle_menu(
    status_line: str,
    start_modes: Sequence[str],
    *,
    has_last_recording: bool,
    recent_recordings: MenuItem | None = None,
) -> list[MenuItem]:
    """Return the menu the resident shows while no recording runs.

    Parameters
    ----------
    status_line
        What the resident is showing, such as "Not recording", shown disabled at the top.
    start_modes
        The modes to offer a start for, the configured one first; at most two are shown.
    has_last_recording
        Whether there is a recording to open; without one "Open the last recording" is left out.
    recent_recordings
        The "Recent recordings" submenu (``recent_recordings_item``); None leaves it out.

    Returns
    -------
    list[MenuItem]
        The status line, a separator, one or two start items, a separator, "Open the last recording" when there is
        one, "Recent recordings" when given, "Open recordings folder", a separator and "Quit duotape".
    """
    start_item_ids = (START_CONFIGURED_ITEM_ID, START_OTHER_ITEM_ID)
    start_items = [
        MenuItem(item_id, start_label(mode)) for item_id, mode in zip(start_item_ids, start_modes, strict=False)
    ]
    last_recording_items = (
        [MenuItem(OPEN_LAST_RECORDING_ITEM_ID, OPEN_LAST_RECORDING_LABEL)] if has_last_recording else []
    )
    recent_recordings_items = [recent_recordings] if recent_recordings is not None else []
    return [
        MenuItem(STATUS_ITEM_ID, status_line, enabled=False),
        MenuItem(STATUS_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        *start_items,
        MenuItem(IDLE_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        *last_recording_items,
        *recent_recordings_items,
        MenuItem(OPEN_RECORDINGS_ITEM_ID, OPEN_RECORDINGS_LABEL),
        MenuItem(QUIT_SEPARATOR_ITEM_ID, "", item_type=SEPARATOR_ITEM_TYPE),
        MenuItem(QUIT_ITEM_ID, QUIT_LABEL),
    ]


def item_properties(item: MenuItem) -> MenuProperties:
    """Return an item's dbusmenu properties (a separator carries only its type; a submenu carries its mark)."""
    if item.item_type == SEPARATOR_ITEM_TYPE:
        return {"type": SEPARATOR_ITEM_TYPE, "visible": True}
    properties: MenuProperties = {"label": item.label, "enabled": item.enabled, "visible": True}
    if item.children:
        properties["children-display"] = SUBMENU_CHILDREN_DISPLAY
    return properties


def _menu_node(item: MenuItem) -> MenuNode:
    """Return ``item`` as a layout node, with its submenu's nodes, at every depth, as its children."""
    return item.item_id, item_properties(item), [_menu_node(child) for child in item.children]


def build_layout(items: Sequence[MenuItem], revision: int) -> tuple[int, MenuNode]:
    """Return ``(revision, (0, root properties, [child, …]))``, the answer to dbusmenu's ``GetLayout``.

    Every submenu is included, at every depth: an item's children are its node's children.
    """
    children: list[MenuNode] = [_menu_node(item) for item in items]
    root: MenuNode = (ROOT_ITEM_ID, {"children-display": SUBMENU_CHILDREN_DISPLAY}, children)
    return revision, root


def menu_nodes(items: Sequence[MenuItem]) -> list[MenuNode]:
    """Return the layout node of every item at every depth, depth-first, without the root.

    Parameters
    ----------
    items
        The menu's top-level items, as ``build_layout`` takes them.

    Returns
    -------
    list[MenuNode]
        Each item's node, followed by the nodes of its submenu, in menu order.
    """
    nodes: list[MenuNode] = []
    for item in items:
        nodes.append(_menu_node(item))
        nodes.extend(menu_nodes(item.children))
    return nodes


def submenu_item_ids(items: Sequence[MenuItem]) -> set[int]:
    """Return the ids of the items, at any depth, that open a submenu (the root is not counted)."""
    return {node_id for node_id, _properties, children in menu_nodes(items) if children}


def find_menu_node(root: MenuNode, item_id: int) -> MenuNode | None:
    """Return the node with ``item_id`` in the tree under ``root`` (``root`` itself included), or None."""
    node_id, _properties, children = root
    if node_id == item_id:
        return root
    for child in children:
        found = find_menu_node(child, item_id)
        if found is not None:
            return found
    return None


def trim_layout_depth(node: MenuNode, depth: int) -> MenuNode:
    """Return ``node`` with its tree cut to ``depth`` levels below it, as ``GetLayout``'s ``recursionDepth`` asks.

    Parameters
    ----------
    node
        The node whose subtree is sent.
    depth
        ``ALL_LEVELS_DEPTH`` (-1) keeps every level; 0 keeps the node alone; ``n`` keeps ``n`` levels below it. A
        trimmed node keeps its properties, so a submenu still says it has children.

    Returns
    -------
    MenuNode
        A new node; ``node`` is not changed.
    """
    node_id, properties, children = node
    if depth == 0:
        return node_id, properties, []
    child_depth = depth if depth == ALL_LEVELS_DEPTH else depth - 1
    return node_id, properties, [trim_layout_depth(child, child_depth) for child in children]
