"""duotape's settings: built-in defaults, overridden by an optional TOML file.

The file lives at ``$DUOTAPE_CONFIG`` or ``$XDG_CONFIG_HOME/duotape/config.toml``. Every key is optional; an unknown
key or a value of the wrong type is an error, so a typo never silently falls back to a default.
"""

from __future__ import annotations

import difflib
import os
import re
import tomllib
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from duotape.call_guard import SoftCapAutoStop

VIDEO_MODE = "video"
AUDIO_MODE = "audio"
RECORDING_MODES = (VIDEO_MODE, AUDIO_MODE)
USER_DIRS_FILE_NAME = "user-dirs.dirs"
# A line of user-dirs.dirs: XDG_DOCUMENTS_DIR="$HOME/Dokumente", or an absolute path. Nothing else is valid there.
DOCUMENTS_DIR_ENTRY_PATTERN = re.compile(r'^\s*XDG_DOCUMENTS_DIR\s*=\s*"(?P<value>[^"]*)"\s*$', re.MULTILINE)
HOME_VARIABLE = "$HOME"
FALLBACK_DOCUMENTS_FOLDER_NAME = "Documents"
RECORDINGS_FOLDER_NAME = "Recordings"
SECONDS_PER_MINUTE = 60
CONFIG_ENV_VAR = "DUOTAPE_CONFIG"
CONFIG_FILE_NAME = "config.toml"
VAD_MODEL_FILE_NAME = "ggml-silero-v5.1.2.bin"
# Multilingual, so it transcribes any language whisper knows; [transcription.models] can name a better one per language.
DEFAULT_MODEL_FILE_NAME = "ggml-large-v3-turbo.bin"
DEFAULT_WHISPER_THREADS = 4
# A whisper language code: two or three lower-case letters ("en", "de", "haw"). It also becomes a desktop action
# identifier and a bare command-line argument, so nothing else may get through.
LANGUAGE_CODE_PATTERN = re.compile(r"[a-z]{2,3}")


class ConfigError(ValueError):
    """Raised when the config file cannot be read or holds an unknown key or an invalid value."""


def is_language_code(value: str) -> bool:
    """Return whether ``value`` is a whisper language code: two or three lower-case letters."""
    return LANGUAGE_CODE_PATTERN.fullmatch(value) is not None


def _check_language_code(dotted_key: str, value: str) -> None:
    if not is_language_code(value):
        raise ConfigError(f'{dotted_key} must be a language code such as "en" or "de", not {value!r}')


def xdg_config_home() -> Path:
    """Return ``$XDG_CONFIG_HOME``, or ``~/.config`` when it is unset or empty."""
    return Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")


def xdg_data_home() -> Path:
    """Return ``$XDG_DATA_HOME``, or ``~/.local/share`` when it is unset or empty."""
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")


def documents_dir() -> Path:
    """Return the desktop's Documents folder, from ``user-dirs.dirs``, or ``~/Documents`` without a usable entry.

    The folder's name is in the desktop's language (``~/Dokumente`` on a German desktop).
    """
    home = Path.home()
    fallback = home / FALLBACK_DOCUMENTS_FOLDER_NAME
    try:
        user_dirs = (xdg_config_home() / USER_DIRS_FILE_NAME).read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return fallback
    entries = DOCUMENTS_DIR_ENTRY_PATTERN.findall(user_dirs)
    if not entries:
        return fallback
    # The file is sourced by a shell, so the last entry wins.
    value = entries[-1]
    if value == HOME_VARIABLE or value.startswith(f"{HOME_VARIABLE}/"):
        return home / value.removeprefix(HOME_VARIABLE).lstrip("/")
    if value.startswith("/"):
        return Path(value)
    return fallback


def default_recordings_dir() -> Path:
    """Return the default recordings folder: ``Recordings`` in the desktop's Documents folder."""
    return documents_dir() / RECORDINGS_FOLDER_NAME


def default_config_path() -> Path:
    """Return the config file path: a non-empty ``$DUOTAPE_CONFIG``, else ``$XDG_CONFIG_HOME/duotape/config.toml``."""
    override = os.environ.get(CONFIG_ENV_VAR)
    return Path(override).expanduser() if override else xdg_config_home() / "duotape" / CONFIG_FILE_NAME


def default_transcriber_home() -> Path:
    """Return where duotape looks for whisper.cpp (``bin/``) and its models (``models/``) by default."""
    return xdg_data_home() / "duotape" / "whisper"


@dataclass(frozen=True)
class TranscriberSettings:
    """Where whisper.cpp and its models are.

    Attributes
    ----------
    whisper_cli
        The ``whisper-cli`` binary.
    library_dir
        The folder holding the ggml and whisper shared libraries it loads.
    vad_model
        The Silero voice-activity model.
    default_model
        The multilingual whisper model, used for every language that has no model of its own.
    models
        A whisper model for a spoken language code, used instead of the default model for that language.
    threads
        CPU threads whisper.cpp may use beside the GPU.
    """

    whisper_cli: Path
    library_dir: Path
    vad_model: Path
    default_model: Path
    models: dict[str, Path] = field(default_factory=dict)
    threads: int = DEFAULT_WHISPER_THREADS

    @classmethod
    def under(cls, home: Path) -> TranscriberSettings:
        """Return the standard layout under one folder: ``bin/whisper-cli`` and ``models/<file>``."""
        models_dir = home / "models"
        return cls(
            whisper_cli=home / "bin/whisper-cli",
            library_dir=home / "bin",
            vad_model=models_dir / VAD_MODEL_FILE_NAME,
            default_model=models_dir / DEFAULT_MODEL_FILE_NAME,
        )

    def model_for(self, language: str) -> Path:
        """Return the model for a spoken language: its own model if one is configured, else the default model."""
        return self.models.get(language, self.default_model)


@dataclass(frozen=True)
class Settings:
    """Everything a session needs to know that is not chosen per recording.

    Attributes
    ----------
    recordings_dir
        Where each meeting gets its own private folder.
    default_mode
        ``"audio"`` (the default) or ``"video"`` (OBS screen capture plus audio, run ``duotape setup-obs`` first).
    default_title
        The title used in folder names when none is given.
    microphone, speaker
        A PipeWire node name, or ``"default"`` for the current default source or sink. duotape never changes the
        defaults, nor a headset's profile: WirePlumber puts a headset in call mode while its microphone is recorded.
    transcribe_after_stop
        Run the local transcription after every recording.
    language
        The default spoken language for transcription.
    my_label, their_label
        How the transcript names the microphone side and the far side.
    transcriber
        Where whisper.cpp and its models are.
    obs_profile, obs_collection
        The OBS profile and scene collection duotape creates and launches.
    call_end_grace_s
        How long the call app must have released the microphone before duotape asks whether to stop.
    call_end_auto_stop_s
        How long an unanswered stop prompt waits before duotape stops by itself.
    soft_cap_s
        Recording length after which duotape asks whether to keep going.
    soft_cap_auto_stop
        What that question does when nobody answers it: stop unless a call is running, always stop, or never.
    ignored_capture_apps
        Application names whose microphone use does not count as a call (e.g. an always-on voice typer).
    launcher_languages
        Languages that get a "start recording" action of their own in the launcher entry, in menu order.
    launcher_stay_in_tray
        Whether a recording started from the launcher's menu leaves duotape in the tray afterwards.
    """

    recordings_dir: Path = field(default_factory=default_recordings_dir)
    default_mode: str = AUDIO_MODE
    default_title: str = "meeting"
    microphone: str = "default"
    speaker: str = "default"
    transcribe_after_stop: bool = True
    language: str = "en"
    my_label: str = "Me"
    their_label: str = "Them"
    transcriber: TranscriberSettings = field(
        default_factory=lambda: TranscriberSettings.under(default_transcriber_home())
    )
    obs_profile: str = "Meeting"
    obs_collection: str = "Meeting"
    call_end_grace_s: int = 2 * SECONDS_PER_MINUTE
    call_end_auto_stop_s: int = 5 * SECONDS_PER_MINUTE
    soft_cap_s: int = 240 * SECONDS_PER_MINUTE
    soft_cap_auto_stop: SoftCapAutoStop = SoftCapAutoStop.UNLESS_IN_CALL
    ignored_capture_apps: tuple[str, ...] = ()
    launcher_languages: tuple[str, ...] = ()
    launcher_stay_in_tray: bool = True


@dataclass(frozen=True)
class _Option:
    """How one TOML key maps onto a ``Settings`` field.

    A ``convert`` that rejects a value raises a ``ConfigError`` saying what is wrong with it, worded to follow the key
    (``"must be one of …"``); ``_convert_value`` puts the key in front.
    """

    field_name: str
    expected_type: type
    convert: Callable[[Any], Any] = lambda value: value


def _expand_path(value: str) -> Path:
    """Expand ``~``, and place a relative path in the home folder.

    duotape's processes run in different folders (the session in the home folder, the transcription in the meeting
    folder), so a path relative to the current folder would name different files in each.

    Raises
    ------
    ConfigError
        If the path starts with ``~name`` and no user is called ``name`` (``~Documents/…`` for ``~/Documents/…``).
    """
    try:
        expanded_path = Path(value).expanduser()
    except RuntimeError as err:
        # Path.expanduser reads "~name" as the home folder of the user called name, and cannot find one for it.
        unknown_user_home = f"names the home folder of a user who does not exist ({value!r})"
        raise ConfigError(f"{unknown_user_home}; write '~/' for your own") from err
    return Path.home() / expanded_path


def _convert_value(dotted_key: str, convert: Callable[[Any], Any], value: Any) -> Any:
    """Convert a config value, naming its key in the ``ConfigError`` a rejected value raises.

    Parameters
    ----------
    dotted_key
        The key, such as ``"recording.folder"``.
    convert
        The conversion; its ``ConfigError`` is worded to follow the key.
    value
        The value from the file.

    Returns
    -------
    Any
        The converted value.

    Raises
    ------
    ConfigError
        If the conversion rejects the value; the message starts with the key.
    """
    try:
        return convert(value)
    except ConfigError as err:
        raise ConfigError(f"{dotted_key} {err}") from err


def _minutes_to_seconds(value: int) -> int:
    return value * SECONDS_PER_MINUTE


def _soft_cap_auto_stop(value: str) -> SoftCapAutoStop:
    try:
        return SoftCapAutoStop(value)
    except ValueError:
        allowed_values = ", ".join(f'"{mode}"' for mode in SoftCapAutoStop)
        raise ConfigError(f"must be one of {allowed_values}, not {value!r}") from None


# Keys of each TOML section. [transcription] path keys and [transcription.models] are handled separately because
# they build the nested TranscriberSettings.
OPTIONS_BY_SECTION: dict[str, dict[str, _Option]] = {
    "recording": {
        "folder": _Option("recordings_dir", str, _expand_path),
        "mode": _Option("default_mode", str),
        "title": _Option("default_title", str),
    },
    "audio": {
        "microphone": _Option("microphone", str),
        "speaker": _Option("speaker", str),
    },
    "transcription": {
        "enabled": _Option("transcribe_after_stop", bool),
        "language": _Option("language", str),
        "my_label": _Option("my_label", str),
        "their_label": _Option("their_label", str),
    },
    "obs": {
        "profile": _Option("obs_profile", str),
        "collection": _Option("obs_collection", str),
    },
    "guard": {
        "call_end_grace_seconds": _Option("call_end_grace_s", int),
        "call_end_auto_stop_seconds": _Option("call_end_auto_stop_s", int),
        "soft_cap_minutes": _Option("soft_cap_s", int, _minutes_to_seconds),
        "soft_cap_auto_stop": _Option("soft_cap_auto_stop", str, _soft_cap_auto_stop),
        "ignored_capture_apps": _Option("ignored_capture_apps", list, tuple),
    },
    "launcher": {
        "languages": _Option("launcher_languages", list, tuple),
        "stay_in_tray": _Option("launcher_stay_in_tray", bool),
    },
}
TRANSCRIBER_PATH_KEYS = ("home", "whisper_cli", "library_dir", "vad_model", "default_model")
TRANSCRIBER_EXTRA_KEYS = (*TRANSCRIBER_PATH_KEYS, "threads", "models")
# The Settings fields that must be positive, each with the config key the user wrote (not the internal name).
POSITIVE_INT_KEYS = {
    "call_end_grace_s": "guard.call_end_grace_seconds",
    "call_end_auto_stop_s": "guard.call_end_auto_stop_seconds",
    "soft_cap_s": "guard.soft_cap_minutes",
}
# TOML's names for the Python types an option may expect, each with its article, so an error speaks the config
# file's language.
TOML_TYPE_DESCRIPTIONS = {str: "a string", int: "an integer", bool: "a boolean", list: "a list", dict: "a table"}
# How alike a mistyped key and a real one must be for an error to suggest the real one (difflib's ratio, 0 to 1).
KEY_SUGGESTION_CUTOFF = 0.6


def _check_type(dotted_key: str, value: Any, expected_type: type) -> None:
    # bool is a subclass of int in Python, so an int option must reject true/false explicitly.
    is_bool_for_int = expected_type is int and isinstance(value, bool)
    if not isinstance(value, expected_type) or is_bool_for_int:
        toml_type_description = TOML_TYPE_DESCRIPTIONS[expected_type]
        raise ConfigError(f"{dotted_key} must be {toml_type_description}, not {value!r}")
    if isinstance(value, list) and not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{dotted_key} must be a list of strings")


def _read_transcriber(section: Mapping[str, Any]) -> TranscriberSettings:
    """Build the transcriber settings from the [transcription] section's path keys and models table."""
    for key in TRANSCRIBER_PATH_KEYS:
        if key in section:
            _check_type(f"transcription.{key}", section[key], str)

    def path_or_base(key: str, base_path: Path) -> Path:
        if key not in section:
            return base_path
        return _convert_value(f"transcription.{key}", _expand_path, section[key])

    base = TranscriberSettings.under(path_or_base("home", default_transcriber_home()))
    models: dict[str, Path] = {}
    model_table = section.get("models", {})
    _check_type("transcription.models", model_table, dict)
    for language, model_path in model_table.items():
        _check_language_code(f"transcription.models key {language!r}", language)
        model_key = f"transcription.models.{language}"
        _check_type(model_key, model_path, str)
        models[language] = _convert_value(model_key, _expand_path, model_path)
    threads = section.get("threads", base.threads)
    _check_type("transcription.threads", threads, int)
    return TranscriberSettings(
        whisper_cli=path_or_base("whisper_cli", base.whisper_cli),
        library_dir=path_or_base("library_dir", base.library_dir),
        vad_model=path_or_base("vad_model", base.vad_model),
        default_model=path_or_base("default_model", base.default_model),
        models=models,
        threads=threads,
    )


def _validate(settings: Settings) -> None:
    if settings.default_mode not in RECORDING_MODES:
        raise ConfigError(f"recording.mode must be one of {', '.join(RECORDING_MODES)}, not {settings.default_mode!r}")
    _check_language_code("transcription.language", settings.language)
    for language in settings.launcher_languages:
        _check_language_code("launcher.languages", language)
    repeated_languages = sorted(
        {language for language in settings.launcher_languages if settings.launcher_languages.count(language) > 1}
    )
    if repeated_languages:
        raise ConfigError(f"launcher.languages lists {', '.join(repeated_languages)} twice")
    for field_name, dotted_key in POSITIVE_INT_KEYS.items():
        if getattr(settings, field_name) <= 0:
            raise ConfigError(f"{dotted_key} must be positive")


def _keys_of_section(section_name: str) -> list[str]:
    """Return every key a known section accepts, including [transcription]'s path keys, threads and models."""
    extra_keys = TRANSCRIBER_EXTRA_KEYS if section_name == "transcription" else ()
    return [*OPTIONS_BY_SECTION[section_name], *extra_keys]


def _unknown_key_error(section_name: str, key: str) -> ConfigError:
    """Return the error for a key its section does not have, suggesting the section's closest key if one is close.

    Parameters
    ----------
    section_name
        The known section the key was written in.
    key
        The unknown key.

    Returns
    -------
    ConfigError
        "unknown config key <section.key>", with "; did you mean <section.close_key>?" when a key is close enough.
    """
    unknown_key_message = f"unknown config key {section_name}.{key}"
    close_keys = difflib.get_close_matches(key, _keys_of_section(section_name), n=1, cutoff=KEY_SUGGESTION_CUTOFF)
    if not close_keys:
        return ConfigError(unknown_key_message)
    suggested_key = f"{section_name}.{close_keys[0]}"
    return ConfigError(f"{unknown_key_message}; did you mean {suggested_key}?")


def _unknown_section_error(name: str, value: Any) -> ConfigError:
    """Return the error for a top-level name that is not a section.

    Parameters
    ----------
    name
        The name, from a ``[name]`` header or from a ``name = …`` line above every header.
    value
        What it holds: a table for a header, anything else for a value written above every header.

    Returns
    -------
    ConfigError
        For a value above every header whose name is a key of a known section, where that key belongs; otherwise
        "unknown config section [<name>]".
    """
    home_sections = [section_name for section_name in OPTIONS_BY_SECTION if name in _keys_of_section(section_name)]
    if isinstance(value, dict) or not home_sections:
        return ConfigError(f"unknown config section [{name}]")
    home_section_headers = " or ".join(f"[{section_name}]" for section_name in home_sections)
    return ConfigError(f"{name} is outside any [section]; it belongs under {home_section_headers}")


def settings_from_mapping(document: Mapping[str, Any]) -> Settings:
    """Build settings from a parsed TOML document.

    Parameters
    ----------
    document
        The parsed config; missing keys keep their defaults.

    Returns
    -------
    Settings
        The validated settings.

    Raises
    ------
    ConfigError
        On an unknown section or key (with a hint when a known key is close, or was written above every header), a
        value of the wrong type, or an invalid value.
    """
    overrides: dict[str, Any] = {}
    for section_name, section in document.items():
        if section_name not in OPTIONS_BY_SECTION:
            raise _unknown_section_error(section_name, section)
        _check_type(section_name, section, dict)
        options = OPTIONS_BY_SECTION[section_name]
        extra_keys = TRANSCRIBER_EXTRA_KEYS if section_name == "transcription" else ()
        for key, value in section.items():
            dotted_key = f"{section_name}.{key}"
            if key in extra_keys:
                continue
            if key not in options:
                raise _unknown_key_error(section_name, key)
            option = options[key]
            _check_type(dotted_key, value, option.expected_type)
            overrides[option.field_name] = _convert_value(dotted_key, option.convert, value)
    overrides["transcriber"] = _read_transcriber(document.get("transcription", {}))
    settings = Settings(**overrides)
    _validate(settings)
    return settings


def load_settings(path: Path | None = None) -> Settings:
    """Load the settings from the config file, or the defaults when there is no file.

    Parameters
    ----------
    path
        The config file; ``default_config_path()`` when omitted.

    Returns
    -------
    Settings
        The validated settings.

    Raises
    ------
    ConfigError
        If the file cannot be read, is not UTF-8 text or valid TOML, or holds an unknown key or an invalid value
        (a path in the home folder of a user who does not exist included); the message starts with the file's path.
    """
    config_path = path or default_config_path()
    try:
        config_text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return settings_from_mapping({})
    except OSError as err:
        raise ConfigError(f"{config_path}: cannot read the file: {err.strerror or err}") from err
    except UnicodeDecodeError as err:
        # read_text decodes the whole file in one call, so the error's object is the file's bytes.
        undecodable_line_number = err.object[: err.start].count(b"\n") + 1
        raise ConfigError(
            f"{config_path}: line {undecodable_line_number} is not UTF-8 text; save the file as UTF-8"
        ) from err
    try:
        document = tomllib.loads(config_text)
    except tomllib.TOMLDecodeError as err:
        raise ConfigError(f"{config_path}: not valid TOML: {err}") from err
    try:
        return settings_from_mapping(document)
    except ConfigError as err:
        raise ConfigError(f"{config_path}: {err}") from err


DEFAULT_CONFIG_TEMPLATE = """\
# duotape settings. Every key is optional; the values shown are the defaults.
# Commented-out keys depend on this machine; uncomment and edit them as needed.

[recording]
# folder = "~/Documents/Recordings" # default: Recordings in your Documents folder, in your desktop's language
mode = "audio"                       # or "video", to record the screen through OBS too (run duotape setup-obs first)
title = "meeting"                    # used in folder names when no --title is given

[audio]
microphone = "default"               # a PipeWire node name (wpctl status --name), or "default"
speaker = "default"                  # a PipeWire node name (wpctl status --name), or "default"

[transcription]
enabled = true                       # transcribe locally after every recording
language = "en"                      # the spoken language, as a whisper code: "en", "de", "fr", ...
my_label = "Me"
their_label = "Them"
# home = "~/.local/share/duotape/whisper"   # holds bin/whisper-cli and models/
# whisper_cli = "..."                         # or set each path on its own
# library_dir = "..."
# vad_model = "..."
# default_model = "..."                       # multilingual; used for every language without a model below
# threads = 4

# [transcription.models]                    # a model for one language, used instead of default_model
# de = "~/.local/share/duotape/whisper/models/a-model-fine-tuned-for-german.bin"

[obs]
profile = "Meeting"
collection = "Meeting"

[guard]
call_end_grace_seconds = 120         # after the call app releases the mic this long, ask whether to stop
call_end_auto_stop_seconds = 300     # stop by itself when that question goes unanswered this long
soft_cap_minutes = 240               # ask whether to keep going after this long
# If nobody answers: "unless-in-call" stops once the call ends (at most one soft cap later); or "always", "never".
soft_cap_auto_stop = "unless-in-call"
ignored_capture_apps = []            # apps whose mic use is not a call, e.g. ["Voice Typer"]

[launcher]
# The launcher entry's menu is written at install time: after changing languages, run duotape install-desktop again.
languages = []                       # a "start recording" action per language, e.g. ["de"]
# stay_in_tray = true          # a recording started from the launcher's menu leaves duotape in the tray
"""
