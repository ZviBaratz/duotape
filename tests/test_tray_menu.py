from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

from duotape.recent_recordings import RecentMeeting
from duotape.tray_menu import (
    DISCARD_ITEM_ID,
    DISCARD_LABEL,
    DISCARD_SEPARATOR_ITEM_ID,
    FIRST_WARNING_ITEM_ID,
    FOLDER_SEPARATOR_ITEM_ID,
    IDLE_SEPARATOR_ITEM_ID,
    OPEN_FOLDER_ITEM_ID,
    OPEN_LAST_RECORDING_ITEM_ID,
    OPEN_RECORDINGS_ITEM_ID,
    QUIT_ITEM_ID,
    QUIT_SEPARATOR_ITEM_ID,
    RECENT_RECORDINGS_ITEM_ID,
    STANDARD_ITEM_TYPE,
    START_CONFIGURED_ITEM_ID,
    START_OTHER_ITEM_ID,
    STATUS_ITEM_ID,
    STATUS_SEPARATOR_ITEM_ID,
    STOP_AND_SAVE_ITEM_ID,
    STOP_WITHOUT_TRANSCRIPT_ITEM_ID,
    MeetingItemIds,
    MenuItem,
    RecentTarget,
    build_layout,
    find_menu_node,
    idle_menu,
    menu_nodes,
    recent_recordings_item,
    recording_menu,
    start_label,
    stopping_menu,
    submenu_item_ids,
    trim_layout_depth,
)

# A two-level menu: an outer item whose submenu holds an inner item with its own submenu of two leaves.
OUTER_ITEM_ID = 40
INNER_ITEM_ID = 41
FIRST_LEAF_ITEM_ID = 42
SECOND_LEAF_ITEM_ID = 43
TOP_LEVEL_ITEM_ID = 44
UNKNOWN_ITEM_ID = 999


def nested_menu() -> list[MenuItem]:
    """Return a top-level item, then an outer submenu holding an inner submenu of two leaves."""
    leaves = (MenuItem(FIRST_LEAF_ITEM_ID, "First leaf"), MenuItem(SECOND_LEAF_ITEM_ID, "Second leaf"))
    inner = MenuItem(INNER_ITEM_ID, "Inner", children=leaves)
    return [MenuItem(TOP_LEVEL_ITEM_ID, "Top level"), MenuItem(OUTER_ITEM_ID, "Outer", children=(inner,))]


def test_the_recording_layout_is_one_submenu_of_items_in_order() -> None:
    warning_lines = ["⚠ Your microphone track has stopped", "⚠ The other side's track has stopped"]
    revision, root = build_layout(recording_menu("Recording 12:34 · audio only", warning_lines), revision=7)
    assert revision == 7
    root_id, root_properties, children = root
    assert root_id == 0
    assert root_properties["children-display"] == "submenu"
    assert [child[0] for child in children] == [
        STATUS_ITEM_ID,
        FIRST_WARNING_ITEM_ID,
        FIRST_WARNING_ITEM_ID + 1,
        STATUS_SEPARATOR_ITEM_ID,
        STOP_AND_SAVE_ITEM_ID,
        STOP_WITHOUT_TRANSCRIPT_ITEM_ID,
        FOLDER_SEPARATOR_ITEM_ID,
        OPEN_FOLDER_ITEM_ID,
    ]
    assert all(child[2] == [] for child in children)


def test_separator_and_disabled_status_line() -> None:
    _revision, (_root_id, _root_properties, children) = build_layout(recording_menu("Recording 00:05"), revision=1)
    properties_by_id = {child[0]: child[1] for child in children}
    assert properties_by_id[STATUS_ITEM_ID]["label"] == "Recording 00:05"
    assert properties_by_id[STATUS_ITEM_ID]["enabled"] is False
    assert properties_by_id[FOLDER_SEPARATOR_ITEM_ID]["type"] == "separator"
    assert "label" not in properties_by_id[FOLDER_SEPARATOR_ITEM_ID]
    assert properties_by_id[STOP_AND_SAVE_ITEM_ID]["enabled"] is True


def test_the_menu_lists_each_active_warning_under_the_status_line() -> None:
    items = recording_menu("Recording 12:34 · audio only", ["Your microphone track has stopped"])
    labels = [item.label for item in items if item.item_type == STANDARD_ITEM_TYPE]
    assert labels == [
        "Recording 12:34 · audio only",
        "⚠ Your microphone track has stopped",
        "Stop and save",
        "Stop without transcript",
        "Open this meeting's folder",
    ]
    assert [item.enabled for item in items[:2]] == [False, False]
    assert len({item.item_id for item in items}) == len(items)


def test_without_warnings_the_menu_has_one_separator_between_status_and_stops() -> None:
    items = recording_menu("Recording 00:05 · audio only")
    assert [item.item_id for item in items] == [
        STATUS_ITEM_ID,
        STATUS_SEPARATOR_ITEM_ID,
        STOP_AND_SAVE_ITEM_ID,
        STOP_WITHOUT_TRANSCRIPT_ITEM_ID,
        FOLDER_SEPARATOR_ITEM_ID,
        OPEN_FOLDER_ITEM_ID,
    ]


def test_the_stopping_menu_has_the_status_and_the_folder_only() -> None:
    menu = stopping_menu("Saving…")
    assert [item.item_id for item in menu] == [STATUS_ITEM_ID, STATUS_SEPARATOR_ITEM_ID, OPEN_FOLDER_ITEM_ID]
    assert menu[0].label == "Saving…"
    assert not menu[0].enabled


def test_the_discard_item_comes_last_after_a_separator() -> None:
    items = recording_menu("Recording 12:34", can_discard=True)
    assert [item.item_id for item in items][-3:] == [OPEN_FOLDER_ITEM_ID, DISCARD_SEPARATOR_ITEM_ID, DISCARD_ITEM_ID]
    assert items[-1].label == DISCARD_LABEL == "Discard recording…"
    assert items[-1].enabled


def test_without_buttons_the_menu_has_no_discard_item() -> None:
    item_ids = [item.item_id for item in recording_menu("Recording 12:34")]
    assert DISCARD_ITEM_ID not in item_ids and DISCARD_SEPARATOR_ITEM_ID not in item_ids


def test_a_stopping_menu_has_no_discard_item() -> None:
    assert DISCARD_ITEM_ID not in [item.item_id for item in stopping_menu("Saving…")]


def test_the_idle_menu_offers_the_given_modes_in_order() -> None:
    items = idle_menu("Not recording", ["video", "audio"], has_last_recording=True)
    assert [item.item_id for item in items] == [
        STATUS_ITEM_ID,
        STATUS_SEPARATOR_ITEM_ID,
        START_CONFIGURED_ITEM_ID,
        START_OTHER_ITEM_ID,
        IDLE_SEPARATOR_ITEM_ID,
        OPEN_LAST_RECORDING_ITEM_ID,
        OPEN_RECORDINGS_ITEM_ID,
        QUIT_SEPARATOR_ITEM_ID,
        QUIT_ITEM_ID,
    ]
    labels_by_id = {item.item_id: item.label for item in items}
    assert labels_by_id[START_CONFIGURED_ITEM_ID] == "Start recording (video + audio)"
    assert labels_by_id[START_OTHER_ITEM_ID] == "Start recording (audio only)"
    assert labels_by_id[OPEN_LAST_RECORDING_ITEM_ID] == "Open the last recording"
    assert labels_by_id[OPEN_RECORDINGS_ITEM_ID] == "Open recordings folder"
    assert labels_by_id[QUIT_ITEM_ID] == "Quit duotape"
    assert start_label("audio") == "Start recording (audio only)"
    assert items[0].enabled is False


def test_the_idle_menu_offers_one_start_when_given_one_mode() -> None:
    item_ids = [item.item_id for item in idle_menu("Not recording", ["audio"], has_last_recording=True)]
    assert START_CONFIGURED_ITEM_ID in item_ids
    assert START_OTHER_ITEM_ID not in item_ids


def test_the_idle_menu_offers_the_last_recording_only_when_there_is_one() -> None:
    with_last = idle_menu("Not recording", ["audio"], has_last_recording=True)
    without_last = idle_menu("Not recording", ["audio"], has_last_recording=False)
    assert OPEN_LAST_RECORDING_ITEM_ID in [item.item_id for item in with_last]
    assert OPEN_LAST_RECORDING_ITEM_ID not in [item.item_id for item in without_last]
    assert OPEN_RECORDINGS_ITEM_ID in [item.item_id for item in without_last]


def test_a_submenu_is_served_with_its_children() -> None:
    _revision, (_root_id, _root_properties, children) = build_layout(nested_menu(), revision=3)
    top_level, outer = children
    assert "children-display" not in top_level[1]
    assert top_level[2] == []
    outer_id, outer_properties, outer_children = outer
    assert outer_id == OUTER_ITEM_ID
    assert outer_properties["children-display"] == "submenu"
    assert outer_properties["label"] == "Outer"
    (inner,) = outer_children
    assert inner[0] == INNER_ITEM_ID
    assert inner[1]["children-display"] == "submenu"
    assert [leaf[0] for leaf in inner[2]] == [FIRST_LEAF_ITEM_ID, SECOND_LEAF_ITEM_ID]
    assert [leaf[1]["label"] for leaf in inner[2]] == ["First leaf", "Second leaf"]


def test_menu_nodes_lists_nested_items() -> None:
    assert [node[0] for node in menu_nodes(nested_menu())] == [
        TOP_LEVEL_ITEM_ID,
        OUTER_ITEM_ID,
        INNER_ITEM_ID,
        FIRST_LEAF_ITEM_ID,
        SECOND_LEAF_ITEM_ID,
    ]


def test_find_menu_node_finds_a_nested_item_and_none_for_an_unknown_id() -> None:
    _revision, root = build_layout(nested_menu(), revision=1)
    found = find_menu_node(root, SECOND_LEAF_ITEM_ID)
    assert found is not None
    assert found[1]["label"] == "Second leaf"
    assert find_menu_node(root, 0) is root
    assert find_menu_node(root, UNKNOWN_ITEM_ID) is None


def test_trim_layout_depth_keeps_the_levels_asked() -> None:
    _revision, root = build_layout(nested_menu(), revision=1)

    def node_ids_by_depth(node: tuple) -> list[list[int]]:
        levels: list[list[int]] = []
        current = [node]
        while current:
            levels.append([each[0] for each in current])
            current = [child for each in current for child in each[2]]
        return levels

    everything = [[0], [TOP_LEVEL_ITEM_ID, OUTER_ITEM_ID], [INNER_ITEM_ID], [FIRST_LEAF_ITEM_ID, SECOND_LEAF_ITEM_ID]]
    assert node_ids_by_depth(trim_layout_depth(root, -1)) == everything
    assert node_ids_by_depth(trim_layout_depth(root, 0)) == everything[:1]
    assert node_ids_by_depth(trim_layout_depth(root, 1)) == everything[:2]
    assert node_ids_by_depth(trim_layout_depth(root, 2)) == everything[:3]
    trimmed_root = trim_layout_depth(root, 1)
    outer = trimmed_root[2][1]
    assert outer[1]["children-display"] == "submenu"


def test_submenu_item_ids_names_every_item_with_children_at_any_depth() -> None:
    assert submenu_item_ids(nested_menu()) == {OUTER_ITEM_ID, INNER_ITEM_ID}
    assert submenu_item_ids([MenuItem(TOP_LEVEL_ITEM_ID, "Top level")]) == set()


TODAY = date(2026, 12, 4)
RECORDINGS_DIR = Path("/recordings")


def meeting_with(name: str, started_at: datetime, *, title: str | None = None, has_files: bool = True) -> RecentMeeting:
    """Return a meeting in ``RECORDINGS_DIR / name``, with all three files or none."""
    folder = RECORDINGS_DIR / name
    return RecentMeeting(
        folder=folder,
        started_at=started_at,
        title=title,
        listening_copy=folder / f"{name}_mixed.opus" if has_files else None,
        video=folder / f"{name}.mp4" if has_files else None,
        transcript=folder / f"{name}_transcript.md" if has_files else None,
    )


FULL_MEETING = meeting_with("2026-12-02_0936_meeting", datetime(2026, 12, 2, 9, 36))
BARE_MEETING = meeting_with(
    "2026-12-01_1400_weekly-sync", datetime(2026, 12, 1, 14, 0), title="weekly sync", has_files=False
)


def test_the_recent_submenu_lists_each_meeting_with_its_present_files() -> None:
    recent, _targets = recent_recordings_item([FULL_MEETING, BARE_MEETING], MeetingItemIds(), TODAY)
    assert recent is not None
    assert recent.item_id == RECENT_RECORDINGS_ITEM_ID
    assert recent.label == "Recent recordings"
    full, bare = recent.children
    assert full.label == "Wed 2 Dec, 09:36"
    assert [action.label for action in full.children] == [
        "Play",
        "Watch the video",
        "Open the transcript",
        "Open folder",
    ]
    assert bare.label == "Tue 1 Dec, 14:00 · weekly sync"
    assert [action.label for action in bare.children] == ["Open folder"]


def test_each_item_maps_to_its_file_or_folder() -> None:
    recent, targets = recent_recordings_item([FULL_MEETING, BARE_MEETING], MeetingItemIds(), TODAY)
    assert recent is not None
    full, bare = recent.children
    play, watch, transcript, full_folder = (action.item_id for action in full.children)
    (bare_folder,) = (action.item_id for action in bare.children)
    assert FULL_MEETING.listening_copy is not None
    assert FULL_MEETING.video is not None
    assert FULL_MEETING.transcript is not None
    assert targets == {
        play: RecentTarget(FULL_MEETING.listening_copy, is_folder=False),
        watch: RecentTarget(FULL_MEETING.video, is_folder=False),
        transcript: RecentTarget(FULL_MEETING.transcript, is_folder=False),
        full_folder: RecentTarget(FULL_MEETING.folder, is_folder=True),
        bare_folder: RecentTarget(BARE_MEETING.folder, is_folder=True),
    }
    every_id = [RECENT_RECORDINGS_ITEM_ID, full.item_id, bare.item_id, *targets]
    assert len(set(every_id)) == len(every_id)


def test_a_meeting_keeps_its_ids_when_a_newer_one_arrives() -> None:
    ids = MeetingItemIds()
    before, targets_before = recent_recordings_item([FULL_MEETING, BARE_MEETING], ids, TODAY)
    newer = meeting_with("2026-12-03_1000_meeting", datetime(2026, 12, 3, 10, 0))
    after, targets_after = recent_recordings_item([newer, FULL_MEETING, BARE_MEETING], ids, TODAY)
    assert before is not None and after is not None
    assert [meeting.item_id for meeting in after.children[1:]] == [meeting.item_id for meeting in before.children]
    assert newer.folder not in {target.path for target in targets_before.values()}
    assert all(targets_after[item_id] == target for item_id, target in targets_before.items())


def test_no_meetings_gives_no_submenu() -> None:
    assert recent_recordings_item([], MeetingItemIds(), TODAY) == (None, {})


def test_the_idle_menu_puts_recent_recordings_before_open_recordings_folder() -> None:
    recent, _targets = recent_recordings_item([FULL_MEETING], MeetingItemIds(), TODAY)
    for has_last_recording in (True, False):
        items = idle_menu("Not recording", ["audio"], has_last_recording=has_last_recording, recent_recordings=recent)
        item_ids = [item.item_id for item in items]
        recent_position = item_ids.index(RECENT_RECORDINGS_ITEM_ID)
        assert item_ids[recent_position + 1] == OPEN_RECORDINGS_ITEM_ID
        if has_last_recording:
            assert item_ids[recent_position - 1] == OPEN_LAST_RECORDING_ITEM_ID
    without_recent = idle_menu("Not recording", ["audio"], has_last_recording=True)
    assert RECENT_RECORDINGS_ITEM_ID not in [item.item_id for item in without_recent]
