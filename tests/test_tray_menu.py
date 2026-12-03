from __future__ import annotations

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
    STANDARD_ITEM_TYPE,
    START_CONFIGURED_ITEM_ID,
    START_OTHER_ITEM_ID,
    STATUS_ITEM_ID,
    STATUS_SEPARATOR_ITEM_ID,
    STOP_AND_SAVE_ITEM_ID,
    STOP_WITHOUT_TRANSCRIPT_ITEM_ID,
    build_layout,
    idle_menu,
    recording_menu,
    start_label,
    stopping_menu,
)


def test_layout_shape() -> None:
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
