"""install-desktop and uninstall-desktop, run into temporary XDG folders with fake desktop tools first on PATH."""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from duotape.config import DEFAULT_CONFIG_TEMPLATE, Settings, load_settings
from duotape.desktop_install import DesktopInstallError, install_desktop
from duotape.desktop_uninstall import uninstall_desktop
from duotape.obs_collection import write_meeting_collection
from duotape.obs_encoder import SOFTWARE_ENCODER, EncoderChoice
from duotape.obs_setup import install_control_script, write_meeting_profile
from duotape.package_data import ICON_NAMES, RETIRED_ICON_NAMES, icon_file
from fake_desktop_tools import (
    DESKTOP_DATABASE_LOG_FILE_NAME,
    DUOTAPE_KEYBINDING_PATH,
    OTHER_KEYBINDING_PATH,
    TrialDesktop,
    logged_desktop_database_runs,
    logged_gsettings_writes,
    read_custom_list,
    set_custom_list,
)

SOFTWARE_CHOICE = EncoderChoice(SOFTWARE_ENCODER, None)
READ_ONLY_FOLDER_MODE = 0o500
PRIVATE_FOLDER_MODE = 0o700
STALE_MODIFICATION_TIME = 0


@pytest.fixture
def launcher(tmp_path: Path) -> Path:
    launcher_file = tmp_path / "venv" / "bin" / "duotape"
    launcher_file.parent.mkdir(parents=True)
    launcher_file.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher_file.chmod(0o755)
    return launcher_file


def write_config(desktop: TrialDesktop, text: str) -> None:
    desktop.config_file.parent.mkdir(parents=True, exist_ok=True)
    desktop.config_file.write_text(text, encoding="utf-8")


def set_up_obs_like_setup_obs(desktop: TrialDesktop, settings: Settings) -> None:
    """Write what ``duotape setup-obs`` writes, beside another profile and collection of the user's own."""
    installed_script = install_control_script()
    write_meeting_profile(desktop.obs_config_dir, settings, SOFTWARE_CHOICE)
    write_meeting_collection(desktop.obs_config_dir, settings, installed_script)
    streaming_profile = desktop.obs_config_dir / "basic" / "profiles" / "Streaming"
    streaming_profile.mkdir(parents=True)
    (streaming_profile / "basic.ini").write_text("[General]\nName=Streaming\n", encoding="utf-8")
    scenes_dir = desktop.obs_config_dir / "basic" / "scenes"
    (scenes_dir / "Streaming.json").write_text('{"name": "Streaming"}', encoding="utf-8")


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


# install-desktop


def test_install_writes_an_entry_that_runs_the_launcher(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    entry_lines = trial_desktop.desktop_entry.read_text(encoding="utf-8").splitlines()
    assert f"Exec={launcher} tray" in entry_lines
    assert "Icon=duotape" in entry_lines


def test_the_entry_has_an_action_per_launcher_language(trial_desktop: TrialDesktop, launcher: Path) -> None:
    write_config(trial_desktop, '[launcher]\nlanguages = ["de"]\n')
    install_desktop(launcher)
    entry_lines = trial_desktop.desktop_entry.read_text(encoding="utf-8").splitlines()
    assert "Actions=start;start-de;" in entry_lines
    assert f"Exec={launcher} start --from-launcher --language de" in entry_lines


@pytest.mark.parametrize(
    ("config_text", "has_audio_only_action"),
    [("", False), ('[recording]\nmode = "audio"\n', False), ('[recording]\nmode = "video"\n', True)],
)
def test_install_desktop_shows_audio_only_only_for_video_mode(
    trial_desktop: TrialDesktop, launcher: Path, config_text: str, has_audio_only_action: bool
) -> None:
    write_config(trial_desktop, config_text)
    install_desktop(launcher)
    entry_lines = trial_desktop.desktop_entry.read_text(encoding="utf-8").splitlines()
    assert ("[Desktop Action audio-only]" in entry_lines) is has_audio_only_action
    actions_value = next(line for line in entry_lines if line.startswith("Actions=")).removeprefix("Actions=")
    action_ids = actions_value.split(";")
    assert ("audio-only" in action_ids) is has_audio_only_action


@pytest.mark.skipif(shutil.which("desktop-file-validate") is None, reason="desktop-file-validate is not installed")
def test_the_installed_entry_is_a_valid_desktop_entry(trial_desktop: TrialDesktop, launcher: Path) -> None:
    write_config(trial_desktop, '[launcher]\nlanguages = ["de", "fr"]\n')
    install_desktop(launcher)
    validator = shutil.which("desktop-file-validate")
    assert validator is not None
    completed = subprocess.run(
        [validator, str(trial_desktop.desktop_entry)], capture_output=True, text=True, check=False
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def test_running_install_again_takes_up_a_changed_language_list(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    write_config(trial_desktop, '[launcher]\nlanguages = ["fr"]\n')
    install_desktop(launcher)
    assert "Actions=start;start-fr;" in trial_desktop.desktop_entry.read_text(encoding="utf-8")


def test_install_copies_the_icons(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    for icon_name in ICON_NAMES:
        installed_icon = trial_desktop.icons_dir / f"{icon_name}.svg"
        assert installed_icon.read_bytes() == icon_file(icon_name).read_bytes()


def test_install_tells_a_running_desktop_the_icon_theme_changed(trial_desktop: TrialDesktop, launcher: Path) -> None:
    # GTK and GNOME Shell rescan the theme only when its folder's modification time changes, and a new file in
    # scalable/apps changes only that of apps/.
    trial_desktop.icons_dir.mkdir(parents=True)
    os.utime(trial_desktop.icon_theme_dir, (STALE_MODIFICATION_TIME, STALE_MODIFICATION_TIME))
    install_desktop(launcher)
    assert trial_desktop.icon_theme_dir.stat().st_mtime > STALE_MODIFICATION_TIME


def refuse_to_set_times(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make ``os.utime`` fail as it does on a folder that belongs to someone else."""

    def refuse(_path: object, *_arguments: object, **_options: object) -> None:
        raise PermissionError(errno.EPERM, "Operation not permitted")

    monkeypatch.setattr(os, "utime", refuse)


def test_install_goes_on_when_the_icon_theme_folders_time_cannot_be_set(
    trial_desktop: TrialDesktop,
    launcher: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    refuse_to_set_times(monkeypatch)
    install_desktop(launcher)
    assert trial_desktop.desktop_entry.exists()
    assert "note: cannot mark the icon theme" in capsys.readouterr().err


def test_install_writes_a_private_default_config_when_there_is_none(
    trial_desktop: TrialDesktop, launcher: Path
) -> None:
    install_desktop(launcher)
    assert trial_desktop.config_file.read_text(encoding="utf-8") == DEFAULT_CONFIG_TEMPLATE
    assert mode_of(trial_desktop.config_file) == 0o600
    assert mode_of(trial_desktop.config_file.parent) == 0o700


def test_install_leaves_an_existing_config_as_it_is(
    trial_desktop: TrialDesktop, launcher: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    own_config = '[recording]\nmode = "audio"\n'
    write_config(trial_desktop, own_config)
    install_desktop(launcher)
    assert trial_desktop.config_file.read_text(encoding="utf-8") == own_config
    assert "kept as it is" in capsys.readouterr().out


def test_a_new_config_note_does_not_ask_for_an_edit(
    trial_desktop: TrialDesktop, launcher: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install_desktop(launcher)
    config_line = next(line for line in capsys.readouterr().out.splitlines() if line.startswith("config:"))
    # Only the parenthesised note is searched: the line also holds the temporary path, which may contain "edit".
    config_note = re.search(r"\(new[^)]*\)", config_line)
    assert config_note is not None
    assert config_note.group() == "(new; it works as it is with the README's whisper.cpp steps)"
    assert "edit" not in config_note.group()


def test_the_default_config_goes_where_duotape_config_points(
    trial_desktop: TrialDesktop, launcher: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared_folder = tmp_path / "elsewhere"
    shared_folder.mkdir(mode=0o755)
    shared_folder.chmod(0o755)
    monkeypatch.setenv("DUOTAPE_CONFIG", str(shared_folder / "duotape.toml"))
    install_desktop(launcher)
    assert (shared_folder / "duotape.toml").read_text(encoding="utf-8") == DEFAULT_CONFIG_TEMPLATE
    # A folder duotape did not create keeps its mode; only the file is private.
    assert mode_of(shared_folder) == 0o755
    assert not trial_desktop.config_file.exists()


def test_an_invalid_config_fails_before_anything_is_written(trial_desktop: TrialDesktop, launcher: Path) -> None:
    previous_entry = "[Desktop Entry]\nName=the entry from before\n"
    trial_desktop.applications_dir.mkdir(parents=True)
    trial_desktop.desktop_entry.write_text(previous_entry, encoding="utf-8")
    write_config(trial_desktop, '[launcher]\nlanguages = ["en-US"]\n')
    with pytest.raises(DesktopInstallError, match="launcher.languages"):
        install_desktop(launcher)
    assert trial_desktop.desktop_entry.read_text(encoding="utf-8") == previous_entry
    assert not trial_desktop.icons_dir.exists()


def test_install_refreshes_the_desktop_database(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    assert logged_desktop_database_runs(trial_desktop.store) == [f"-q {trial_desktop.applications_dir}"]


@pytest.mark.usefixtures("without_desktop_tools")
def test_install_without_the_desktop_database_tool_still_succeeds(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    assert trial_desktop.desktop_entry.is_file()


def test_install_names_the_next_steps(
    trial_desktop: TrialDesktop, launcher: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    install_desktop(launcher)
    printed = capsys.readouterr().out
    assert "duotape doctor" in printed
    assert "duotape setup-obs" in printed
    assert "duotape gnome-shortcut install" in printed


# uninstall-desktop


def test_uninstall_removes_the_entry_the_icons_and_the_control_script(
    trial_desktop: TrialDesktop, launcher: Path
) -> None:
    install_desktop(launcher)
    install_control_script()
    assert uninstall_desktop() is True
    assert not trial_desktop.desktop_entry.exists()
    assert not any(trial_desktop.icons_dir.iterdir())
    assert not trial_desktop.control_script.exists()
    # Its folders went with it, being empty.
    assert not (trial_desktop.data_home / "duotape").exists()


def test_uninstall_removes_the_retired_saving_icon(trial_desktop: TrialDesktop, launcher: Path) -> None:
    # An installation from before the idle and working icons left duotape-saving.svg behind.
    install_desktop(launcher)
    leftover_icons = [trial_desktop.icons_dir / f"{icon_name}.svg" for icon_name in RETIRED_ICON_NAMES]
    for leftover_icon in leftover_icons:
        leftover_icon.write_text("<svg/>", encoding="utf-8")
    assert uninstall_desktop() is True
    assert not any(leftover_icon.exists() for leftover_icon in leftover_icons)
    assert not any(trial_desktop.icons_dir.iterdir())


def test_uninstall_tells_a_running_desktop_the_icon_theme_changed(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    os.utime(trial_desktop.icon_theme_dir, (STALE_MODIFICATION_TIME, STALE_MODIFICATION_TIME))
    assert uninstall_desktop() is True
    assert trial_desktop.icon_theme_dir.stat().st_mtime > STALE_MODIFICATION_TIME


def test_uninstall_goes_on_when_the_icon_theme_folders_time_cannot_be_set(
    trial_desktop: TrialDesktop,
    launcher: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    install_desktop(launcher)
    refuse_to_set_times(monkeypatch)
    assert uninstall_desktop() is True
    assert not trial_desktop.desktop_entry.exists()
    assert "note: cannot mark the icon theme" in capsys.readouterr().err


def test_uninstall_without_an_icon_theme_folder_is_not_an_error(
    trial_desktop: TrialDesktop, capsys: pytest.CaptureFixture[str]
) -> None:
    assert not trial_desktop.icon_theme_dir.exists()
    assert uninstall_desktop() is True
    assert not trial_desktop.icon_theme_dir.exists()
    assert "icon theme" not in capsys.readouterr().err


def test_uninstall_keeps_what_else_is_in_duotapes_data_folder(
    trial_desktop: TrialDesktop, capfd: pytest.CaptureFixture[str]
) -> None:
    # The README puts a whisper.cpp build and its models (gigabytes) there.
    model = trial_desktop.data_home / "duotape" / "whisper" / "models" / "ggml-large-v3-turbo.bin"
    model.parent.mkdir(parents=True)
    model.write_bytes(b"model")
    install_control_script()
    assert uninstall_desktop() is True
    assert model.read_bytes() == b"model"
    assert f"kept {trial_desktop.data_home / 'duotape'}" in capfd.readouterr().out


def test_uninstall_keeps_the_config(
    trial_desktop: TrialDesktop, launcher: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    install_desktop(launcher)
    assert uninstall_desktop() is True
    assert trial_desktop.config_file.read_text(encoding="utf-8") == DEFAULT_CONFIG_TEMPLATE
    assert "--purge-config" in capfd.readouterr().out


def test_purge_config_removes_the_config_folder(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    (trial_desktop.config_file.parent / "config.toml.orig").write_text("an older copy", encoding="utf-8")
    assert uninstall_desktop(purge_config=True) is True
    assert not trial_desktop.config_file.parent.exists()


def test_purge_config_removes_only_the_file_duotape_config_names(
    trial_desktop: TrialDesktop, launcher: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared_folder = tmp_path / "elsewhere"
    shared_folder.mkdir()
    (shared_folder / "notes.txt").write_text("not duotape's", encoding="utf-8")
    monkeypatch.setenv("DUOTAPE_CONFIG", str(shared_folder / "duotape.toml"))
    install_desktop(launcher)
    assert uninstall_desktop(purge_config=True) is True
    assert not (shared_folder / "duotape.toml").exists()
    assert (shared_folder / "notes.txt").read_text(encoding="utf-8") == "not duotape's"


def test_uninstall_removes_a_registered_gnome_shortcut(trial_desktop: TrialDesktop) -> None:
    set_custom_list(trial_desktop.store, repr([OTHER_KEYBINDING_PATH, DUOTAPE_KEYBINDING_PATH]))
    assert uninstall_desktop() is True
    assert read_custom_list(trial_desktop.store) == repr([OTHER_KEYBINDING_PATH])


def test_uninstall_writes_no_gnome_setting_without_a_duotape_shortcut(trial_desktop: TrialDesktop) -> None:
    set_custom_list(trial_desktop.store, repr([OTHER_KEYBINDING_PATH]))
    assert uninstall_desktop() is True
    assert logged_gsettings_writes(trial_desktop.store) == []


@pytest.mark.usefixtures("without_desktop_tools")
def test_uninstall_without_gsettings_still_removes_the_rest(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    assert uninstall_desktop() is True
    assert not trial_desktop.desktop_entry.exists()


def test_uninstall_refreshes_the_desktop_database(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    (trial_desktop.store / DESKTOP_DATABASE_LOG_FILE_NAME).unlink()
    uninstall_desktop()
    assert logged_desktop_database_runs(trial_desktop.store) == [f"-q {trial_desktop.applications_dir}"]


def test_uninstall_never_touches_recordings(trial_desktop: TrialDesktop, launcher: Path) -> None:
    install_desktop(launcher)
    recordings_dir = load_settings().recordings_dir
    recording = recordings_dir / "2026-11-27_1000_meeting" / "2026-11-27_1000_meeting.mka"
    recording.parent.mkdir(parents=True)
    recording.write_bytes(b"audio")
    set_up_obs_like_setup_obs(trial_desktop, Settings())
    uninstall_desktop(purge_config=True, remove_obs_profile=True, is_obs_running=lambda: False)
    assert recording.read_bytes() == b"audio"


# uninstall-desktop --remove-obs-profile


def test_without_the_flag_the_obs_profile_is_kept(
    trial_desktop: TrialDesktop, capfd: pytest.CaptureFixture[str]
) -> None:
    set_up_obs_like_setup_obs(trial_desktop, Settings())
    assert uninstall_desktop(is_obs_running=lambda: False) is True
    assert (trial_desktop.obs_config_dir / "basic" / "profiles" / "Meeting" / "basic.ini").is_file()
    assert "--remove-obs-profile" in capfd.readouterr().out


def test_remove_obs_profile_removes_the_profile_and_collection_with_their_backups(
    trial_desktop: TrialDesktop,
) -> None:
    set_up_obs_like_setup_obs(trial_desktop, Settings())
    scenes_dir = trial_desktop.obs_config_dir / "basic" / "scenes"
    (scenes_dir / "Meeting.json.20261126-101500.bak").write_text("{}", encoding="utf-8")
    (scenes_dir / "Meeting.json.bak").write_text("{}", encoding="utf-8")
    assert uninstall_desktop(remove_obs_profile=True, is_obs_running=lambda: False) is True
    assert not (trial_desktop.obs_config_dir / "basic" / "profiles" / "Meeting").exists()
    assert sorted(path.name for path in scenes_dir.iterdir()) == ["Streaming.json"]
    assert (trial_desktop.obs_config_dir / "basic" / "profiles" / "Streaming" / "basic.ini").is_file()


def test_remove_obs_profile_uses_the_names_in_the_config_even_when_purging_it(
    trial_desktop: TrialDesktop,
) -> None:
    write_config(trial_desktop, '[obs]\nprofile = "Calls"\ncollection = "Calls"\n')
    set_up_obs_like_setup_obs(trial_desktop, load_settings())
    assert uninstall_desktop(purge_config=True, remove_obs_profile=True, is_obs_running=lambda: False) is True
    assert not (trial_desktop.obs_config_dir / "basic" / "profiles" / "Calls").exists()
    assert not (trial_desktop.obs_config_dir / "basic" / "scenes" / "Calls.json").exists()


def test_remove_obs_profile_refuses_while_obs_runs(
    trial_desktop: TrialDesktop, capfd: pytest.CaptureFixture[str]
) -> None:
    # OBS writes its profile and collection back when it exits.
    set_up_obs_like_setup_obs(trial_desktop, Settings())
    assert uninstall_desktop(remove_obs_profile=True, is_obs_running=lambda: True) is False
    assert (trial_desktop.obs_config_dir / "basic" / "profiles" / "Meeting" / "basic.ini").is_file()
    assert (trial_desktop.obs_config_dir / "basic" / "scenes" / "Meeting.json").is_file()
    assert "close OBS" in capfd.readouterr().err


def test_remove_obs_profile_keeps_a_collection_that_does_not_load_duotapes_script(
    trial_desktop: TrialDesktop, capfd: pytest.CaptureFixture[str]
) -> None:
    set_up_obs_like_setup_obs(trial_desktop, Settings())
    own_collection = trial_desktop.obs_config_dir / "basic" / "scenes" / "Meeting.json"
    own_collection.write_text('{"name": "Meeting", "modules": {}}', encoding="utf-8")
    assert uninstall_desktop(remove_obs_profile=True, is_obs_running=lambda: False) is False
    assert own_collection.is_file()
    assert (trial_desktop.obs_config_dir / "basic" / "profiles" / "Meeting" / "basic.ini").is_file()
    assert "setup-obs" in capfd.readouterr().err


def test_remove_obs_profile_with_nothing_to_remove_succeeds(trial_desktop: TrialDesktop) -> None:
    assert uninstall_desktop(remove_obs_profile=True, is_obs_running=lambda: False) is True


def test_purge_config_keeps_the_config_when_the_obs_profile_was_kept(
    trial_desktop: TrialDesktop, capfd: pytest.CaptureFixture[str]
) -> None:
    # The profile's name is in the config: without it, a second run would look for "Meeting" and find nothing.
    write_config(trial_desktop, '[obs]\nprofile = "Calls"\ncollection = "Calls"\n')
    set_up_obs_like_setup_obs(trial_desktop, load_settings())
    assert uninstall_desktop(purge_config=True, remove_obs_profile=True, is_obs_running=lambda: True) is False
    assert trial_desktop.config_file.is_file()
    assert (trial_desktop.obs_config_dir / "basic" / "profiles" / "Calls" / "basic.ini").is_file()
    assert f"kept {trial_desktop.config_file}" in capfd.readouterr().err


def test_uninstall_removes_a_dangling_link_at_the_entry(trial_desktop: TrialDesktop) -> None:
    trial_desktop.applications_dir.mkdir(parents=True)
    trial_desktop.desktop_entry.symlink_to(trial_desktop.home / "gone.desktop")
    assert uninstall_desktop() is True
    assert not trial_desktop.desktop_entry.is_symlink()


def test_purge_config_never_follows_a_linked_config_folder(
    trial_desktop: TrialDesktop, tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    # A dotfiles manager may link ~/.config/duotape to a folder of its own; that folder is not duotape's to delete.
    managed_folder = tmp_path / "dotfiles" / "duotape"
    managed_folder.mkdir(parents=True)
    (managed_folder / "config.toml").write_text("", encoding="utf-8")
    trial_desktop.config_home.mkdir()
    (trial_desktop.config_home / "duotape").symlink_to(managed_folder)
    assert uninstall_desktop(purge_config=True) is False
    assert (managed_folder / "config.toml").is_file()
    assert "symbolic link" in capfd.readouterr().err


def test_uninstall_without_a_config_does_not_claim_to_keep_one(
    trial_desktop: TrialDesktop, capfd: pytest.CaptureFixture[str]
) -> None:
    assert uninstall_desktop() is True
    assert str(trial_desktop.config_file) not in capfd.readouterr().out


def test_a_config_that_cannot_be_written_or_removed_is_reported(
    trial_desktop: TrialDesktop, launcher: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The disk fills after the config is created, and its folder no longer lets the half-written file be removed.
    config_dir = trial_desktop.config_file.parent
    config_dir.mkdir(parents=True)

    def fill_the_disk_and_lock_the_folder(descriptor: int, *_arguments: object, **_options: object) -> None:
        os.close(descriptor)
        config_dir.chmod(READ_ONLY_FOLDER_MODE)
        raise OSError(errno.ENOSPC, "No space left on device")

    try:
        with monkeypatch.context() as patch:
            patch.setattr("duotape.desktop_install.os.fdopen", fill_the_disk_and_lock_the_folder)
            with pytest.raises(DesktopInstallError, match="cannot write the default config"):
                install_desktop(launcher)
    finally:
        config_dir.chmod(PRIVATE_FOLDER_MODE)
    assert not trial_desktop.desktop_entry.exists()
