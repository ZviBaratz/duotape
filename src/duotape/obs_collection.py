"""OBS's ``Meeting`` scene collection: one scene with the screen capture, and the two audio sources on their tracks.

The collection is written from scratch, so ``setup-obs`` needs no default collection from OBS (``Untitled.json``
used to be copied, and a renamed, translated or edited one broke setup). Every source carries the fields OBS 32.1
saves for it, so nothing is left to OBS's defaults for a missing key. Fields OBS adds by itself when it saves
(``prev_ver``, ``canvas_uuid``, the format ``version``) are left out, as in collections from before OBS 31.

The scene holds one PipeWire screen capture scaled to the canvas; the first launch asks which monitor to share and
OBS remembers it as a restore token, which a rewrite keeps. Both audio sources start on the system defaults; the
control script points them at the session's devices at each start.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

from duotape.config import Settings
from duotape.fs_utils import replace_file_keeping_a_backup

SCENE_SOURCE_ID = "scene"
SCENE_NAME = "Meeting"
SCREEN_SOURCE_NAME = "Screen"
SCREEN_CAPTURE_SOURCE_ID = "pipewire-screen-capture-source"
DESKTOP_AUDIO_KEY = "DesktopAudioDevice1"
DESKTOP_AUDIO_NAME = "Desktop Audio"
DESKTOP_AUDIO_SOURCE_ID = "pulse_output_capture"
MICROPHONE_KEY = "AuxAudioDevice1"
MICROPHONE_NAME = "Mic/Aux"
MICROPHONE_SOURCE_ID = "pulse_input_capture"
SYSTEM_DEFAULT_DEVICE = "default"
# Where OBS keeps the screen picked in the desktop's screen-share dialog, so the dialog is not shown again.
RESTORE_TOKEN_KEY = "RestoreToken"
CANVAS_WIDTH = 1920
CANVAS_HEIGHT = 1080
# OBS audio track masks: bit 0 = track 1, bit 1 = track 2, bit 2 = track 3.
TRACK_1, TRACK_2, TRACK_3 = 1, 2, 4
NO_TRACKS = 0
MICROPHONE_TRACKS = TRACK_1 | TRACK_2
DESKTOP_AUDIO_TRACKS = TRACK_1 | TRACK_3
# The scene item fits the captured monitor inside the canvas, whatever the monitor's size.
SCALE_TO_INNER_BOUNDS = 2
ALIGN_CENTER = 0
ALIGN_TOP_LEFT = 5
MONITOR_CAPTURE_TYPE = 0
SCENE_ITEM_ID = 1
DEFAULT_TRANSITION_NAME = "Fade"
DEFAULT_TRANSITION_DURATION_MS = 300
# Source uuids are derived from the collection's and the source's names, so an unchanged setup writes the same file.
SOURCE_UUID_NAMESPACE = uuid.UUID("4b1c9e52-8f3a-4d6e-9a7b-2c5d8e1f0a36")


def collection_file(config_dir: Path, settings: Settings) -> Path:
    """Return the Meeting scene collection's file."""
    return config_dir / "basic" / "scenes" / f"{settings.obs_collection}.json"


def _source_uuid(collection_name: str, source_name: str) -> str:
    """Return a source's uuid: unique within the collection, and the same on every run."""
    return str(uuid.uuid5(SOURCE_UUID_NAMESPACE, f"{collection_name}/{source_name}"))


def _source(collection_name: str, name: str, source_id: str, settings: dict[str, Any], mixers: int) -> dict[str, Any]:
    """Return a source with every field OBS saves for one: the given ones, and the neutral values of the rest."""
    return {
        "name": name,
        "uuid": _source_uuid(collection_name, name),
        "id": source_id,
        "versioned_id": source_id,
        "settings": settings,
        "mixers": mixers,
        "sync": 0,
        "flags": 0,
        "volume": 1.0,
        "balance": 0.5,
        "enabled": True,
        "muted": False,
        "push-to-mute": False,
        "push-to-mute-delay": 0,
        "push-to-talk": False,
        "push-to-talk-delay": 0,
        "hotkeys": {},
        "deinterlace_mode": 0,
        "deinterlace_field_order": 0,
        "monitoring_type": 0,
        "private_settings": {},
    }


def _scene_item(screen_source: dict[str, Any]) -> dict[str, Any]:
    """Return the scene's one item: the screen capture, scaled to fit inside the canvas."""
    return {
        "name": screen_source["name"], "source_uuid": screen_source["uuid"], "id": SCENE_ITEM_ID,
        "visible": True, "locked": False, "rot": 0.0, "pos": {"x": 0.0, "y": 0.0}, "scale": {"x": 1.0, "y": 1.0},
        "align": ALIGN_TOP_LEFT, "bounds_type": SCALE_TO_INNER_BOUNDS, "bounds_align": ALIGN_CENTER,
        "bounds": {"x": float(CANVAS_WIDTH), "y": float(CANVAS_HEIGHT)},
        "crop_left": 0, "crop_top": 0, "crop_right": 0, "crop_bottom": 0, "group_item_backup": False,
        "scale_filter": "disable", "blend_method": "default", "blend_type": "normal", "show_transition": {},
        "hide_transition": {}, "private_settings": {},
    }  # fmt: skip


def build_meeting_collection(settings: Settings, script_path: Path, restore_token: str | None) -> dict[str, Any]:
    """Return the Meeting scene collection.

    Parameters
    ----------
    settings
        The collection's name.
    script_path
        The control script OBS loads with the collection.
    restore_token
        The screen picked earlier, kept so the screen-share dialog is not shown again; None to ask.

    Returns
    -------
    dict[str, Any]
        The collection, as OBS reads it from JSON.
    """
    collection_name = settings.obs_collection
    screen_settings: dict[str, Any] = {"ShowCursor": True, "capture_type": MONITOR_CAPTURE_TYPE}
    if restore_token is not None:
        screen_settings[RESTORE_TOKEN_KEY] = restore_token
    screen_source = _source(collection_name, SCREEN_SOURCE_NAME, SCREEN_CAPTURE_SOURCE_ID, screen_settings, NO_TRACKS)
    scene_settings = {"id_counter": SCENE_ITEM_ID, "custom_size": False, "items": [_scene_item(screen_source)]}
    scene = _source(collection_name, SCENE_NAME, SCENE_SOURCE_ID, scene_settings, NO_TRACKS)
    device_settings = {"device_id": SYSTEM_DEFAULT_DEVICE}
    desktop_audio = _source(
        collection_name, DESKTOP_AUDIO_NAME, DESKTOP_AUDIO_SOURCE_ID, dict(device_settings), DESKTOP_AUDIO_TRACKS
    )
    microphone = _source(
        collection_name, MICROPHONE_NAME, MICROPHONE_SOURCE_ID, dict(device_settings), MICROPHONE_TRACKS
    )
    return {
        "name": collection_name,
        "sources": [scene, screen_source],
        "groups": [],
        "scene_order": [{"name": SCENE_NAME}],
        "current_scene": SCENE_NAME,
        "current_program_scene": SCENE_NAME,
        DESKTOP_AUDIO_KEY: desktop_audio,
        MICROPHONE_KEY: microphone,
        "transitions": [],
        "current_transition": DEFAULT_TRANSITION_NAME,
        "transition_duration": DEFAULT_TRANSITION_DURATION_MS,
        "modules": {"scripts-tool": [{"path": str(script_path), "settings": {}}]},
    }


def _saved_screen_restore_token(existing_collection_file: Path) -> str | None:
    """Return the restore token OBS saved for the Meeting screen capture (the screen picked once), if any."""
    try:
        existing_collection = json.loads(existing_collection_file.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return None
    if not isinstance(existing_collection, dict):
        return None
    for source in existing_collection.get("sources", []):
        if isinstance(source, dict) and source.get("id") == SCREEN_CAPTURE_SOURCE_ID:
            restore_token = (source.get("settings") or {}).get(RESTORE_TOKEN_KEY)
            return restore_token if isinstance(restore_token, str) and restore_token else None
    return None


def write_meeting_collection(config_dir: Path, settings: Settings, script_path: Path) -> None:
    """Write the Meeting scene collection, keeping the screen picked earlier; back up a collection it changes.

    Parameters
    ----------
    config_dir
        OBS's configuration folder.
    settings
        The collection's name.
    script_path
        The control script OBS loads with the collection.

    Raises
    ------
    OSError
        If the collection cannot be written.
    """
    target_file = collection_file(config_dir, settings)
    target_file.parent.mkdir(parents=True, exist_ok=True)
    collection = build_meeting_collection(settings, script_path, _saved_screen_restore_token(target_file))
    replace_file_keeping_a_backup(target_file, json.dumps(collection, indent=4))
