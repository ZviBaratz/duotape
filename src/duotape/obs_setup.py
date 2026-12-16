"""Create OBS's ``Meeting`` profile and scene collection, and install the duotape control script.

The profile records locally only: Hybrid MP4 (crash-safe and playable without a remux), H.264 on the first GPU that
passes a test encode (software x264 otherwise; see ``obs_encoder``), 1080p30, and three audio tracks (1 = mix,
2 = microphone, 3 = desktop audio). The collection is built in ``obs_collection``.

It never writes ``user.ini``, and leaves every other profile and collection as it is. A file it changes is copied
aside first; one it would not change is left alone. It needs OBS to have started once on its own: OBS's first start
opens a setup wizard whose Apply rewrites the profile in use, which must not be Meeting.
"""

from __future__ import annotations

import configparser
import io
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

from duotape.config import AUDIO_MODE, Settings, default_config_path, xdg_config_home, xdg_data_home
from duotape.fs_utils import atomic_write_text, replace_file_keeping_a_backup
from duotape.obs_collection import (
    CANVAS_HEIGHT,
    CANVAS_WIDTH,
    TRACK_1,
    TRACK_2,
    TRACK_3,
    collection_file,
    write_meeting_collection,
)
from duotape.obs_encoder import EncoderChoice, choose_video_encoder, describe_encoder
from duotape.obs_installation import has_obs_started_once, installation_problem, is_obs_running
from duotape.package_data import OBS_CONTROL_SCRIPT

CONTROL_SCRIPT_NAME = OBS_CONTROL_SCRIPT.name
NEVER_STARTED_MESSAGE = (
    "error: open OBS once and close it, then run this again. Its first start opens a setup wizard (use it or skip "
    "it); after setup, that wizard would open during a meeting and could change the Meeting profile"
)
OBS_RUNNING_MESSAGE = "error: close OBS first, then run this again"
# What is wrong with the folder the Meeting profile saves to, after its path.
NOT_A_FOLDER_STATE = "is not a folder"
MISSING_FOLDER_STATE = "does not exist"
# The video hint's second sentence, after how to make video the default.
ONE_VIDEO_RECORDING_HINT = "For one recording: duotape start --video"
FILENAME_PATTERN = "%CCYY-%MM-%DD_%hh-%mm-%ss_duotape-obs"
RECORDING_FORMAT = "hybrid_mp4"
FRAMES_PER_SECOND = 30
AUDIO_SAMPLE_RATE_HZ = 48000
AUDIO_TRACK_BITRATE_KBPS = 192
PROFILE_FILE_NAME = "basic.ini"
ENCODER_SETTINGS_FILE_NAME = "recordEncoder.json"
VAAPI_DEVICE_KEY = "vaapi_device"
VIDEO_BITRATE_KBPS = 6000
KEYFRAME_INTERVAL_S = 2
RECORDED_TRACKS = TRACK_1 | TRACK_2 | TRACK_3
TRACK_NAMES = {1: "Mix", 2: "Me (microphone)", 3: "Them (desktop audio)"}


def default_obs_config_dir() -> Path:
    """Return OBS's configuration folder."""
    return xdg_config_home() / "obs-studio"


def profile_dir(config_dir: Path, settings: Settings) -> Path:
    """Return the Meeting profile's folder."""
    return config_dir / "basic" / "profiles" / settings.obs_profile


def packaged_control_script() -> Path:
    """Return the control script shipped with duotape."""
    return OBS_CONTROL_SCRIPT


def default_script_home() -> Path:
    """Return where the control script is installed for OBS to load."""
    return xdg_data_home() / "duotape" / "obs"


def install_control_script(script_home: Path | None = None) -> Path:
    """Copy the packaged control script where OBS loads it from, if it changed; return the installed path."""
    target_dir = script_home or default_script_home()
    target_dir.mkdir(parents=True, exist_ok=True)
    installed_script = target_dir / CONTROL_SCRIPT_NAME
    packaged_text = packaged_control_script().read_text(encoding="utf-8")
    installed_text = installed_script.read_text(encoding="utf-8") if installed_script.exists() else None
    if installed_text != packaged_text:
        atomic_write_text(installed_script, packaged_text, mode=0o644)
    return installed_script


def _render_ini(sections: dict[str, dict[str, str]]) -> str:
    """Return an INI file's text in OBS's style (keys keep their case, no spaces around '=')."""
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read_dict(sections)
    ini_text = io.StringIO()
    parser.write(ini_text, space_around_delimiters=False)
    return ini_text.getvalue()


def write_meeting_profile(config_dir: Path, settings: Settings, encoder: EncoderChoice) -> None:
    """Write the Meeting profile: output, video, audio and encoder settings.

    Parameters
    ----------
    config_dir
        OBS's configuration folder.
    settings
        The profile's name and the recordings folder.
    encoder
        The video encoder, and the render node for the GPU one.
    """
    target_dir = profile_dir(config_dir, settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    advanced_output = {
        "RecType": "Standard",
        "RecFilePath": str(settings.recordings_dir),
        "RecFormat2": RECORDING_FORMAT,
        "RecEncoder": encoder.encoder,
        "RecAudioEncoder": "ffmpeg_aac",
        "RecTracks": str(RECORDED_TRACKS),
        "RecRB": "false",
        "RecSplitFile": "false",
    }
    for track_number, track_name in TRACK_NAMES.items():
        advanced_output[f"Track{track_number}Name"] = track_name
        advanced_output[f"Track{track_number}Bitrate"] = str(AUDIO_TRACK_BITRATE_KBPS)
    profile_text = _render_ini(
        {
            "General": {"Name": settings.obs_profile},
            "Output": {"Mode": "Advanced", "FilenameFormatting": FILENAME_PATTERN, "OverwriteIfExists": "false"},
            "AdvOut": advanced_output,
            "Video": {
                "BaseCX": str(CANVAS_WIDTH),
                "BaseCY": str(CANVAS_HEIGHT),
                "OutputCX": str(CANVAS_WIDTH),
                "OutputCY": str(CANVAS_HEIGHT),
                "FPSType": "0",
                "FPSCommon": str(FRAMES_PER_SECOND),
                "AutoRemux": "false",
            },
            "Audio": {"SampleRate": str(AUDIO_SAMPLE_RATE_HZ), "ChannelSetup": "Stereo"},
        },
    )
    replace_file_keeping_a_backup(target_dir / PROFILE_FILE_NAME, profile_text)
    encoder_settings: dict[str, Any] = {
        "rate_control": "CBR",
        "bitrate": VIDEO_BITRATE_KBPS,
        "keyint_sec": KEYFRAME_INTERVAL_S,
    }
    if encoder.vaapi_device is not None:
        encoder_settings[VAAPI_DEVICE_KEY] = str(encoder.vaapi_device)
    replace_file_keeping_a_backup(target_dir / ENCODER_SETTINGS_FILE_NAME, json.dumps(encoder_settings))


def _read_profile_settings(target_dir: Path) -> configparser.ConfigParser | None:
    """Return the profile's ``basic.ini``, parsed with its keys' case kept; None when it cannot be read or parsed.

    A missing file parses as empty.
    """
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    try:
        # utf-8-sig: OBS also reads a file that starts with a byte-order mark.
        profile_text = (target_dir / PROFILE_FILE_NAME).read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return parser
    except (OSError, UnicodeDecodeError):
        return None
    try:
        parser.read_string(profile_text)
    except configparser.Error:
        return None
    return parser


def read_profile_recordings_dir(config_dir: Path, settings: Settings) -> Path | None:
    """Return the folder the Meeting profile saves OBS's recordings to, or None without a readable profile.

    Parameters
    ----------
    config_dir
        OBS's configuration folder.
    settings
        The profile's name.
    """
    parser = _read_profile_settings(profile_dir(config_dir, settings))
    if parser is None:
        return None
    recordings_dir = parser.get("AdvOut", "RecFilePath", fallback=None)
    return Path(recordings_dir) if recordings_dir else None


def obs_recordings_dir_problem(config_dir: Path, settings: Settings) -> str | None:
    """Return why OBS cannot save the Meeting profile's recordings, or None when it can or there is no profile.

    OBS refuses to record into a folder that is not there, and says why only in its own log. Only a folder other
    than duotape's recordings folder is checked: the session creates that one before it starts OBS.

    Parameters
    ----------
    config_dir
        OBS's configuration folder.
    settings
        The profile's name and duotape's recordings folder.
    """
    obs_recordings_dir = read_profile_recordings_dir(config_dir, settings)
    if obs_recordings_dir is None or obs_recordings_dir == settings.recordings_dir:
        return None
    # os.path rather than Path: a folder that cannot be looked at (a permission error) reads as absent, not a crash.
    if os.path.isdir(obs_recordings_dir):
        return None
    what_is_wrong = NOT_A_FOLDER_STATE if os.path.exists(obs_recordings_dir) else MISSING_FOLDER_STATE
    return f"OBS saves its recordings to {obs_recordings_dir}, which {what_is_wrong} — run 'duotape setup-obs' again"


def read_profile_encoder(config_dir: Path, settings: Settings) -> EncoderChoice | None:
    """Return the encoder the Meeting profile records with, or None when there is no readable profile.

    Parameters
    ----------
    config_dir
        OBS's configuration folder.
    settings
        The profile's name.

    Returns
    -------
    EncoderChoice | None
        The profile's encoder, with its render node when the profile names one.
    """
    target_dir = profile_dir(config_dir, settings)
    parser = _read_profile_settings(target_dir)
    if parser is None:
        return None
    encoder_id = parser.get("AdvOut", "RecEncoder", fallback=None)
    if encoder_id is None:
        return None
    try:
        encoder_settings = json.loads((target_dir / ENCODER_SETTINGS_FILE_NAME).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        encoder_settings = {}
    vaapi_device = encoder_settings.get(VAAPI_DEVICE_KEY) if isinstance(encoder_settings, dict) else None
    return EncoderChoice(encoder_id, Path(vaapi_device) if isinstance(vaapi_device, str) and vaapi_device else None)


def is_meeting_setup_complete(config_dir: Path, settings: Settings) -> bool:
    """Return whether the Meeting profile exists and its collection loads duotape's control script."""
    if not (profile_dir(config_dir, settings) / PROFILE_FILE_NAME).exists():
        return False
    try:
        collection = json.loads(collection_file(config_dir, settings).read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return False
    registered_scripts = collection.get("modules", {}).get("scripts-tool", [])
    return any(Path(script.get("path", "")).name == CONTROL_SCRIPT_NAME for script in registered_scripts)


def video_default_hint(settings: Settings, config_path: Path) -> str | None:
    """Return how to make video the default recording mode, or None when it already is.

    Parameters
    ----------
    settings
        The settings in effect; only ``default_mode`` is read.
    config_path
        The configuration file to edit.

    Returns
    -------
    str | None
        The hint, or None when video is already the default.
    """
    if settings.default_mode != AUDIO_MODE:
        return None
    make_default = f'To record video every time, set mode = "video" under [recording] in {config_path}.'
    return f"{make_default} {ONE_VIDEO_RECORDING_HINT}"


def run_setup(
    settings: Settings,
    *,
    obs_config_dir: Path | None = None,
    find_installation_problem: Callable[[], str | None] = installation_problem,
    is_obs_running: Callable[[], bool] = is_obs_running,
    script_home: Path | None = None,
    choose_encoder: Callable[[], EncoderChoice] = choose_video_encoder,
    config_path: Path | None = None,
) -> int:
    """Create the Meeting profile and collection and install the control script; return an exit code.

    Parameters
    ----------
    settings
        The OBS profile and collection names and the recordings folder.
    obs_config_dir
        OBS's configuration folder (``~/.config/obs-studio`` by default).
    find_installation_problem
        Returns why the installed OBS cannot be used (missing, sandboxed or too old), or None. It is asked first.
    is_obs_running
        Reports whether OBS is open (OBS overwrites its config on exit, so setup refuses while it runs). It is asked
        after the encoder test, which can take seconds per GPU, right before anything is written.
    script_home
        Where to install the control script.
    choose_encoder
        Tests the GPUs and picks the video encoder.
    config_path
        The duotape configuration file named in the video hint (``config.default_config_path()`` by default).

    Returns
    -------
    int
        0 on success, 1 on a refusal or error (the reason is printed).
    """
    problem = find_installation_problem()
    if problem is not None:
        print(f"error: {problem}")
        return 1
    config_dir = obs_config_dir or default_obs_config_dir()
    if not has_obs_started_once(config_dir):
        print(NEVER_STARTED_MESSAGE)
        return 1
    encoder = choose_encoder()
    if is_obs_running():
        print(OBS_RUNNING_MESSAGE)
        return 1
    try:
        installed_script = install_control_script(script_home)
        write_meeting_profile(config_dir, settings, encoder)
        write_meeting_collection(config_dir, settings, installed_script)
    except OSError as err:
        print(f"error: {err}")
        return 1
    print(
        f"Wrote the {settings.obs_profile} profile and collection in {config_dir}; control script: {installed_script}"
    )
    print(f"Video encoder: {describe_encoder(encoder)}")
    video_hint = video_default_hint(settings, config_path or default_config_path())
    if video_hint is not None:
        print(video_hint)
    return 0
