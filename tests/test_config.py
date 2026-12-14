from __future__ import annotations

import os
import pwd
import re
import tomllib
from collections.abc import Callable
from pathlib import Path

import pytest

from duotape.call_guard import SoftCapAutoStop
from duotape.config import (
    CONFIG_ENV_VAR,
    DEFAULT_CONFIG_TEMPLATE,
    ConfigError,
    default_config_path,
    default_recordings_dir,
    default_transcriber_home,
    load_settings,
    settings_from_mapping,
    xdg_config_home,
    xdg_data_home,
)

MULTILINGUAL_MODEL_FILE_NAME = "ggml-large-v3-turbo.bin"
SUITE_HOME_VARIABLES = ("HOME", "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME")
# A variable that is unset, and one set to an empty string, which the XDG specification says to treat as unset.
UNSET_VARIABLE_VALUES = [None, ""]
UNSET_VARIABLE_IDS = ["unset", "empty"]


def test_the_suite_runs_in_a_private_home_folder() -> None:
    # conftest.py moves the home folder before any test module is imported: no test reads or writes the real one
    # (user-dirs.dirs, the recordings folder, whisper.cpp's files under the data folder).
    real_home = Path(pwd.getpwuid(os.getuid()).pw_dir)
    test_home = Path(os.environ["HOME"])
    assert test_home != real_home
    assert (test_home.stat().st_mode & 0o777) == 0o700
    for variable in SUITE_HOME_VARIABLES:
        assert Path(os.environ[variable]).is_relative_to(test_home), variable
    assert default_recordings_dir().is_relative_to(test_home)


def test_the_suite_runs_without_duotape_config() -> None:
    # conftest.py unsets it for the run: a developer's own would point every config read at their real config file.
    assert CONFIG_ENV_VAR not in os.environ
    assert default_config_path().is_relative_to(Path(os.environ["HOME"]))


def unset_variable(monkeypatch: pytest.MonkeyPatch, variable: str, unset_value: str | None) -> None:
    """Remove ``variable`` from the environment (``unset_value`` None), or set it to an empty string."""
    if unset_value is None:
        monkeypatch.delenv(variable, raising=False)
    else:
        monkeypatch.setenv(variable, unset_value)


@pytest.mark.parametrize("unset_value", UNSET_VARIABLE_VALUES, ids=UNSET_VARIABLE_IDS)
@pytest.mark.parametrize(
    ("read_folder", "variable", "folder_in_home"),
    [(xdg_config_home, "XDG_CONFIG_HOME", (".config",)), (xdg_data_home, "XDG_DATA_HOME", (".local", "share"))],
    ids=["config", "data"],
)
def test_an_unset_xdg_folder_falls_back_to_its_place_in_the_home_folder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    read_folder: Callable[[], Path],
    variable: str,
    folder_in_home: tuple[str, ...],
    unset_value: str | None,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    unset_variable(monkeypatch, variable, unset_value)
    assert read_folder() == tmp_path.joinpath(*folder_in_home)


@pytest.mark.parametrize("unset_value", UNSET_VARIABLE_VALUES, ids=UNSET_VARIABLE_IDS)
def test_without_duotape_config_the_config_file_is_in_the_config_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unset_value: str | None
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    unset_variable(monkeypatch, CONFIG_ENV_VAR, unset_value)
    assert default_config_path() == tmp_path / ".config" / "duotape" / "config.toml"


def test_without_xdg_config_home_the_documents_folder_is_read_from_the_home_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Most desktops leave XDG_CONFIG_HOME unset: user-dirs.dirs is then in ~/.config.
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    write_user_dirs(tmp_path / ".config", 'XDG_DOCUMENTS_DIR="$HOME/Dokumente"')
    assert default_recordings_dir() == tmp_path / "Dokumente" / "Recordings"


@pytest.mark.parametrize("removed_key", ["bluetooth_call_mode", "restore_after_stop"])
def test_the_removed_headset_switching_keys_are_rejected(tmp_path: Path, removed_key: str) -> None:
    # WirePlumber switches the headset itself (decision 8); a config that still sets these must say so, not be obeyed.
    config_path = write_config(tmp_path, f"[audio]\n{removed_key} = true\n")
    with pytest.raises(ConfigError, match=removed_key):
        load_settings(config_path)


def write_config(tmp_path: Path, text: str) -> Path:
    config_path = tmp_path / "config.toml"
    config_path.write_text(text, encoding="utf-8")
    return config_path


def test_the_template_defaults_to_audio() -> None:
    assert 'mode = "audio"' in DEFAULT_CONFIG_TEMPLATE


def test_the_template_names_the_command_that_lists_device_names() -> None:
    assert "wpctl status --name" in DEFAULT_CONFIG_TEMPLATE


def test_defaults_when_file_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))  # no user-dirs.dirs
    settings = load_settings(tmp_path / "absent.toml")
    assert settings.default_mode == "audio"
    assert settings.language == "en"
    assert settings.my_label == "Me"
    assert settings.their_label == "Them"
    assert settings.soft_cap_s == 4 * 3600
    assert settings.call_end_grace_s == 120
    assert settings.call_end_auto_stop_s == 300
    assert settings.recordings_dir == Path.home() / "Documents/Recordings"


def test_overrides_and_tilde_expansion(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[recording]\nfolder = "~/x"\nmode = "audio"\n')
    settings = load_settings(config_path)
    assert settings.recordings_dir == Path.home() / "x"
    assert settings.default_mode == "audio"


def test_an_unknown_key_is_rejected_and_named_with_its_section(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[audio]\nmic = "x"\n')
    with pytest.raises(ConfigError, match="audio.mic"):
        load_settings(config_path)


def test_an_unknown_section_is_rejected_and_named(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, "[cloud]\nupload = true\n")
    with pytest.raises(ConfigError, match="cloud"):
        load_settings(config_path)


def test_an_unknown_recording_mode_is_rejected(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[recording]\nmode = "both"\n')
    with pytest.raises(ConfigError, match="mode"):
        load_settings(config_path)


def test_a_value_of_the_wrong_type_is_rejected_and_named_by_its_key(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[guard]\nsoft_cap_minutes = "long"\n')
    with pytest.raises(ConfigError, match="soft_cap_minutes"):
        load_settings(config_path)


def test_malformed_toml_is_rejected_with_the_file_named(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, "[recording\n")
    with pytest.raises(ConfigError, match="config.toml"):
        load_settings(config_path)


def test_transcription_models_and_ignored_apps(tmp_path: Path) -> None:
    config_path = write_config(
        tmp_path,
        '[transcription]\nlanguage = "he"\n[transcription.models]\nhe = "~/m/he.bin"\n'
        '[guard]\nignored_capture_apps = ["Voice Typer"]\n',
    )
    settings = load_settings(config_path)
    assert settings.language == "he"
    assert settings.transcriber.model_for("he") == Path.home() / "m/he.bin"
    assert settings.transcriber.model_for("fr") == settings.transcriber.default_model
    assert settings.ignored_capture_apps == ("Voice Typer",)


def test_a_language_without_its_own_model_uses_the_multilingual_model(tmp_path: Path) -> None:
    transcriber = load_settings(tmp_path / "absent.toml").transcriber
    multilingual_model = default_transcriber_home() / "models" / MULTILINGUAL_MODEL_FILE_NAME
    assert transcriber.models == {}
    assert transcriber.default_model == multilingual_model
    assert transcriber.model_for("he") == multilingual_model
    assert transcriber.model_for("fr") == multilingual_model


def test_default_model_follows_home_unless_set(tmp_path: Path) -> None:
    home_only = load_settings(write_config(tmp_path, '[transcription]\nhome = "~/w"\n'))
    assert home_only.transcriber.default_model == Path.home() / "w/models" / MULTILINGUAL_MODEL_FILE_NAME
    explicit = load_settings(write_config(tmp_path, '[transcription]\ndefault_model = "~/m/multi.bin"\n'))
    assert explicit.transcriber.default_model == Path.home() / "m/multi.bin"


NOT_LANGUAGE_CODES = ["English", "en-US", "EN", "", "e n"]


@pytest.mark.parametrize("value", NOT_LANGUAGE_CODES)
def test_the_spoken_language_must_be_a_language_code(tmp_path: Path, value: str) -> None:
    config_path = write_config(tmp_path, f'[transcription]\nlanguage = "{value}"\n')
    with pytest.raises(ConfigError, match="transcription.language"):
        load_settings(config_path)


@pytest.mark.parametrize("value", NOT_LANGUAGE_CODES)
def test_a_per_language_model_is_keyed_by_a_language_code(tmp_path: Path, value: str) -> None:
    config_path = write_config(tmp_path, f'[transcription.models]\n"{value}" = "~/m/x.bin"\n')
    with pytest.raises(ConfigError, match="transcription.models"):
        load_settings(config_path)


def test_launcher_languages_default_to_none_and_keep_their_order(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "absent.toml").launcher_languages == ()
    config_path = write_config(tmp_path, '[launcher]\nlanguages = ["he", "fr"]\n')
    assert load_settings(config_path).launcher_languages == ("he", "fr")


@pytest.mark.parametrize("value", NOT_LANGUAGE_CODES)
def test_a_launcher_language_must_be_a_language_code(tmp_path: Path, value: str) -> None:
    config_path = write_config(tmp_path, f'[launcher]\nlanguages = ["{value}"]\n')
    with pytest.raises(ConfigError, match="launcher.languages"):
        load_settings(config_path)


def test_a_launcher_language_listed_twice_is_refused(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[launcher]\nlanguages = ["he", "he"]\n')
    with pytest.raises(ConfigError, match="twice"):
        load_settings(config_path)


def test_stay_in_tray_defaults_to_true_and_reads_false(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "absent.toml").launcher_stay_in_tray is True
    config_path = write_config(tmp_path, "[launcher]\nstay_in_tray = false\n")
    assert load_settings(config_path).launcher_stay_in_tray is False


def test_stay_in_tray_must_be_a_boolean(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[launcher]\nstay_in_tray = "yes"\n')
    with pytest.raises(ConfigError, match="launcher.stay_in_tray"):
        load_settings(config_path)


def test_template_parses_to_defaults() -> None:
    template_settings = settings_from_mapping(tomllib.loads(DEFAULT_CONFIG_TEMPLATE))
    default_settings = settings_from_mapping({})
    assert template_settings == default_settings


def test_duotape_config_env_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    config_path = write_config(tmp_path, '[recording]\ntitle = "standup"\n')
    monkeypatch.setenv("DUOTAPE_CONFIG", str(config_path))
    assert load_settings().default_title == "standup"


def test_soft_cap_auto_stop_defaults_to_unless_in_call(tmp_path: Path) -> None:
    assert load_settings(tmp_path / "absent.toml").soft_cap_auto_stop is SoftCapAutoStop.UNLESS_IN_CALL


@pytest.mark.parametrize("mode", list(SoftCapAutoStop))
def test_soft_cap_auto_stop_is_read(tmp_path: Path, mode: SoftCapAutoStop) -> None:
    config_path = write_config(tmp_path, f'[guard]\nsoft_cap_auto_stop = "{mode}"\n')
    assert load_settings(config_path).soft_cap_auto_stop is mode


def test_an_unknown_soft_cap_auto_stop_is_rejected(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[guard]\nsoft_cap_auto_stop = "sometimes"\n')
    with pytest.raises(ConfigError, match="soft_cap_auto_stop must be one of"):
        load_settings(config_path)


def write_user_dirs(config_home: Path, documents_line: str) -> None:
    config_home.mkdir(exist_ok=True)
    user_dirs = f'# written by xdg-user-dirs-update\nXDG_DESKTOP_DIR="$HOME/Schreibtisch"\n{documents_line}\n'
    (config_home / "user-dirs.dirs").write_text(user_dirs, encoding="utf-8")


def test_the_default_folder_is_in_the_desktops_documents_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # On a German desktop the Documents folder is ~/Dokumente.
    write_user_dirs(tmp_path / "config", 'XDG_DOCUMENTS_DIR="$HOME/Dokumente"')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    assert default_recordings_dir() == Path.home() / "Dokumente" / "Recordings"
    assert load_settings(tmp_path / "absent.toml").recordings_dir == Path.home() / "Dokumente" / "Recordings"


def test_an_absolute_documents_folder_is_used_as_written(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_user_dirs(tmp_path / "config", 'XDG_DOCUMENTS_DIR="/data/papers"')
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    assert default_recordings_dir() == Path("/data/papers/Recordings")


@pytest.mark.parametrize(
    "documents_line",
    [
        None,  # no user-dirs.dirs at all
        'XDG_DOCUMENTS_DIR="Dokumente"',  # neither $HOME/… nor absolute: not valid in user-dirs.dirs
        'XDG_MUSIC_DIR="$HOME/Musik"',  # no Documents entry
    ],
)
def test_without_a_usable_documents_entry_the_default_is_documents_recordings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, documents_line: str | None
) -> None:
    config_home = tmp_path / "config"
    if documents_line is not None:
        write_user_dirs(config_home, documents_line)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(config_home))
    assert default_recordings_dir() == Path.home() / "Documents" / "Recordings"


def test_a_relative_path_is_inside_the_home_folder(tmp_path: Path) -> None:
    # The session runs in the home folder and the transcription in the meeting folder, so a path relative to
    # wherever duotape happened to be started named different files in different processes.
    config_path = write_config(tmp_path, '[recording]\nfolder = "Recordings"\n[transcription]\nhome = "w"\n')
    settings = load_settings(config_path)
    assert settings.recordings_dir == Path.home() / "Recordings"
    assert settings.transcriber.whisper_cli.is_relative_to(Path.home() / "w")


def test_a_config_error_names_the_file(tmp_path: Path) -> None:
    config_path = write_config(tmp_path, '[audio]\nmic = "x"\n')
    with pytest.raises(ConfigError, match=re.escape(f"{config_path}: unknown config key audio.mic")):
        load_settings(config_path)


@pytest.mark.parametrize(
    ("config_text", "expected_key"),
    [
        ("[guard]\nsoft_cap_minutes = 0\n", "guard.soft_cap_minutes"),
        ("[guard]\ncall_end_grace_seconds = -1\n", "guard.call_end_grace_seconds"),
        ("[guard]\ncall_end_auto_stop_seconds = 0\n", "guard.call_end_auto_stop_seconds"),
    ],
)
def test_a_non_positive_guard_value_is_named_by_its_key(tmp_path: Path, config_text: str, expected_key: str) -> None:
    with pytest.raises(ConfigError, match=f"{re.escape(expected_key)} must be positive"):
        load_settings(write_config(tmp_path, config_text))


def test_a_wrong_type_is_named_in_toml_words(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="recording.mode must be a string, not 1"):
        load_settings(write_config(tmp_path, "[recording]\nmode = 1\n"))


def test_an_unreadable_file_and_bad_toml_name_the_file_once(tmp_path: Path) -> None:
    bad_toml_path = write_config(tmp_path, "[recording\n")
    with pytest.raises(ConfigError) as bad_toml:
        load_settings(bad_toml_path)
    assert str(bad_toml.value).startswith(f"{bad_toml_path}: ")
    assert str(bad_toml.value).count(str(bad_toml_path)) == 1
    with pytest.raises(ConfigError) as unreadable:
        load_settings(tmp_path)  # a folder cannot be read as a file
    assert str(unreadable.value).startswith(f"{tmp_path}: ")
    assert str(unreadable.value).count(str(tmp_path)) == 1


@pytest.mark.parametrize(
    ("config_text", "expected_key"),
    [
        # The template's folder line with its slash forgotten: "~Documents" is the home folder of a user "Documents".
        ('[recording]\nfolder = "~Documents/Recordings"\n', "recording.folder"),
        ('[transcription]\nhome = "~whisper"\n', "transcription.home"),
        ('[transcription]\nwhisper_cli = "~whisper/bin/whisper-cli"\n', "transcription.whisper_cli"),
        ('[transcription.models]\nde = "~models/de.bin"\n', "transcription.models.de"),
    ],
)
def test_a_path_in_the_home_folder_of_a_user_who_does_not_exist_is_a_config_error(
    tmp_path: Path, config_text: str, expected_key: str
) -> None:
    config_path = write_config(tmp_path, config_text)
    with pytest.raises(ConfigError) as config_error:
        load_settings(config_path)
    message = str(config_error.value)
    assert message.startswith(f"{config_path}: {expected_key} names the home folder of a user who does not exist")
    assert "'~/'" in message


def test_a_file_that_is_not_utf_8_is_a_config_error(tmp_path: Path) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_bytes('[recording]\ntitle = "Besprechung für"\n'.encode("latin-1"))
    with pytest.raises(ConfigError) as config_error:
        load_settings(config_path)
    message = str(config_error.value)
    assert message.startswith(f"{config_path}: line 2 is not UTF-8 text")
    assert message.count(str(config_path)) == 1


@pytest.mark.parametrize(
    ("config_text", "expected_message"),
    [
        ('[guard]\nsoft_cap_minutes = "240"\n', "guard.soft_cap_minutes must be an integer, not '240'"),
        ("[transcription]\nthreads = 4.0\n", "transcription.threads must be an integer, not 4.0"),
        ("[transcription]\nenabled = 1\n", "transcription.enabled must be a boolean, not 1"),
        ('[guard]\nignored_capture_apps = "Voice Typer"\n', "guard.ignored_capture_apps must be a list, not"),
        ("recording = 1\n", "recording must be a table, not 1"),
    ],
)
def test_a_wrong_type_is_named_with_the_right_article(tmp_path: Path, config_text: str, expected_message: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(expected_message)):
        load_settings(write_config(tmp_path, config_text))


@pytest.mark.parametrize(
    ("config_text", "expected_hint"),
    [
        ('[audio]\nmircophone = "x"\n', "unknown config key audio.mircophone; did you mean audio.microphone?"),
        (
            "[transcription]\nthread = 4\n",
            "unknown config key transcription.thread; did you mean transcription.threads?",
        ),
    ],
)
def test_a_mistyped_key_gets_a_hint(tmp_path: Path, config_text: str, expected_hint: str) -> None:
    with pytest.raises(ConfigError, match=re.escape(expected_hint)):
        load_settings(write_config(tmp_path, config_text))


def test_a_key_with_no_close_match_gets_no_hint(tmp_path: Path) -> None:
    with pytest.raises(ConfigError) as config_error:
        load_settings(write_config(tmp_path, '[audio]\nloudness = "x"\n'))
    assert str(config_error.value).endswith("unknown config key audio.loudness")


@pytest.mark.parametrize(
    ("config_text", "expected_message"),
    [
        (
            'mode = "video"\n[audio]\nmicrophone = "default"\n',
            "mode is outside any [section]; it belongs under [recording]",
        ),
        ('home = "~/whisper"\n', "home is outside any [section]; it belongs under [transcription]"),
    ],
)
def test_a_known_key_outside_any_section_says_where_it_belongs(
    tmp_path: Path, config_text: str, expected_message: str
) -> None:
    with pytest.raises(ConfigError, match=re.escape(expected_message)):
        load_settings(write_config(tmp_path, config_text))
