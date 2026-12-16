"""Remove what ``install-desktop`` and ``setup-obs`` added for the current user (``duotape uninstall-desktop``).

Always removed: the tray app's unit is stopped, and the first-launch marker and the autostart entry that runs duotape
are removed; the launcher entry, the icons, the OBS control script, and the GNOME shortcut when one is registered.
On request: the config (``--purge-config``), and OBS's profile and collection from ``setup-obs``
(``--remove-obs-profile``). Those go only while OBS is closed, and only when the collection loads duotape's control
script, so a profile of the user's own that the config happens to name is never removed. Recordings, and anything
else in duotape's data folder such as a whisper.cpp build, are never touched.
"""

from __future__ import annotations

import errno
import os
import shutil
import stat
import sys
from collections.abc import Callable
from pathlib import Path

from duotape.config import ConfigError, default_config_path, load_settings, xdg_config_home, xdg_data_home
from duotape.desktop_exec import main_exec_argv
from duotape.desktop_install import (
    DesktopFolders,
    desktop_folders,
    refresh_desktop_database,
    run_gnome_shortcut,
    tell_desktop_the_icon_theme_changed,
)
from duotape.obs_collection import collection_file
from duotape.obs_installation import is_obs_running
from duotape.obs_setup import (
    CONTROL_SCRIPT_NAME,
    default_obs_config_dir,
    default_script_home,
    is_meeting_setup_complete,
    profile_dir,
)
from duotape.package_data import ICON_NAMES, RETIRED_ICON_NAMES
from duotape.systemd_units import (
    RESIDENT_RUNNING_STATES,
    TRAY_UNIT,
    SystemctlMissingError,
    UnitError,
    stop_unit,
    unit_active_state,
)
from duotape.tray_command import tray_introduced_marker_file

GSETTINGS_TOOL = "gsettings"
DUOTAPE_FOLDER_NAME = "duotape"
BACKUP_SUFFIX_PATTERN = "*.bak"
# rmdir's answers for a folder that is gone already or still holds something that is not duotape's to remove.
FOLDER_LEFT_ALONE_ERRNOS = frozenset({errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST})
AUTOSTART_FOLDER_NAME = "autostart"
AUTOSTART_ENTRY_NAME = "duotape.desktop"
LAUNCHER_PROGRAM_NAME = "duotape"
# An autostart entry is a few lines; a larger file is not one duotape wrote, and is not read whole.
MAX_AUTOSTART_ENTRY_BYTES = 64 * 1024
# Lines of the uninstall report.
OBS_SETUP_KEPT_NOTE = "kept OBS's profile and collection from setup-obs, if any (--remove-obs-profile removes them)"
RECORDINGS_UNTOUCHED_NOTE = "Recordings were not touched."
TRAY_APP_STOPPED_NOTE = "stopped the duotape tray app"
GNOME_SHORTCUT_KEPT_ERROR = "error: the GNOME shortcut was not removed"
# Why OBS's profile and collection were kept: they are not the ones setup-obs wrote.
NOT_FROM_SETUP_OBS_REASON = (
    "they are not as setup-obs left them (the collection does not load duotape's control script)"
)


def _stop_tray_unit_and_wait(unit: str) -> None:
    """Stop a user unit and wait until it has stopped.

    Raises
    ------
    UnitError
        If systemd refuses; the message is the reason alone, for the caller to put in its own sentence.
    """
    try:
        stop_unit(unit, wait=True)
    except UnitError as err:
        raise UnitError(str(err).removeprefix(f"could not stop {unit}: ")) from err


def uninstall_desktop(
    *,
    purge_config: bool = False,
    remove_obs_profile: bool = False,
    is_obs_running: Callable[[], bool] = is_obs_running,
    stop_unit: Callable[[str], None] = _stop_tray_unit_and_wait,
    unit_state: Callable[[str], str] = unit_active_state,
) -> bool:
    """Remove duotape's desktop integration, and what else was asked for.

    Parameters
    ----------
    purge_config
        Also remove the config: duotape's config folder, or only the file when ``DUOTAPE_CONFIG`` names one in
        another folder.
    remove_obs_profile
        Also remove OBS's profile and collection from ``setup-obs``, with their backups.
    is_obs_running
        Reports whether OBS is open (it writes its profile and collection back when it exits).
    stop_unit, unit_state
        Stop a systemd user unit, and read its state; tests pass stand-ins. The tray app's unit is stopped first when
        it runs. A recording runs in its own unit, which is not touched.

    Returns
    -------
    bool
        True when everything asked for was removed. What was not is said on stderr; the other steps still run.
    """
    config_path = default_config_path()
    folders = desktop_folders()
    # First of all, so that no "duotape was uninstalled" notice from the tray app races anything removed below.
    is_tray_app_stopped = _stop_tray_app(stop_unit, unit_state)
    # The OBS profile's name is in the config, so it is read before --purge-config removes the config.
    is_obs_setup_removed = _remove_obs_meeting_setup(config_path, is_obs_running) if remove_obs_profile else True
    outcomes = [
        is_tray_app_stopped,
        is_obs_setup_removed,
        _remove_gnome_shortcut(),
        _remove_launcher_entry(folders),
        _remove_autostart_entry(),
        _remove_icons(folders),
        _remove_tray_marker(),
        _remove_control_script(),
    ]
    if purge_config and not is_obs_setup_removed:
        # Without the config, a second run would look for the default names and miss the profile it kept.
        print(f"error: kept {config_path}: it names the OBS profile and collection that were kept", file=sys.stderr)
        outcomes.append(False)
    elif purge_config:
        outcomes.append(_purge_config(config_path))
    elif config_path.exists():
        print(f"kept {config_path} (--purge-config removes it)")
    if not remove_obs_profile:
        print(OBS_SETUP_KEPT_NOTE)
    print(RECORDINGS_UNTOUCHED_NOTE)
    return all(outcomes)


def _stop_tray_app(stop_unit: Callable[[str], None], unit_state: Callable[[str], str]) -> bool:
    """Stop the tray app's unit when it runs; report a stop that fails and return False.

    Without ``systemctl`` the tray app cannot be running (it runs only as a user unit), so there is nothing to stop.
    """
    try:
        try:
            is_running = unit_state(TRAY_UNIT) in RESIDENT_RUNNING_STATES
        except SystemctlMissingError:
            return True
        if is_running:
            stop_unit(TRAY_UNIT)
    except UnitError as err:
        print(f"error: could not stop the duotape tray app: {err}", file=sys.stderr)
        return False
    if is_running:
        print(TRAY_APP_STOPPED_NOTE)
    return True


def _read_autostart_entry(entry: Path) -> str | None:
    """Read an autostart entry; None, after saying why on stderr, when it is not one to read."""
    try:
        # A symbolic link is read through, and removed as a link by the caller. Only a regular file is opened, so a
        # FIFO or a device never blocks the uninstall.
        if not stat.S_ISREG(entry.stat().st_mode):
            print(f"error: kept {entry}: not a regular file", file=sys.stderr)
            return None
        with entry.open("rb") as handle:
            content = handle.read(MAX_AUTOSTART_ENTRY_BYTES + 1)
    except OSError as err:
        print(f"error: kept {entry}: cannot read it: {err.strerror}", file=sys.stderr)
        return None
    if len(content) > MAX_AUTOSTART_ENTRY_BYTES:
        print(f"error: kept {entry}: it is larger than {MAX_AUTOSTART_ENTRY_BYTES} bytes", file=sys.stderr)
        return None
    return content.decode("utf-8", errors="replace")


def _remove_autostart_entry() -> bool:
    """Remove ``autostart/duotape.desktop`` when it runs a program named ``duotape``; keep it, and say so, otherwise."""
    entry = xdg_config_home() / AUTOSTART_FOLDER_NAME / AUTOSTART_ENTRY_NAME
    if not os.path.lexists(entry):
        return True
    entry_text = _read_autostart_entry(entry)
    if entry_text is None:
        return False
    exec_argv = main_exec_argv(entry_text)
    program_name = Path(exec_argv[0]).name if exec_argv else ""
    if not program_name:
        # No Exec, an empty one, one that cannot be split, or one without a program: nothing says it is duotape's.
        print(f"kept {entry}: it has no usable Exec line")
        return True
    if program_name != LAUNCHER_PROGRAM_NAME:
        print(f"kept {entry}: it runs {program_name}, not {LAUNCHER_PROGRAM_NAME}")
        return True
    return _remove_file(entry)


def _remove_tray_marker() -> bool:
    """Remove the first-launch marker, by its exact name and only as a regular file (never a link or a folder)."""
    marker = tray_introduced_marker_file()
    try:
        is_regular_file = stat.S_ISREG(marker.lstat().st_mode)
    except FileNotFoundError:
        return True
    except OSError as err:
        print(f"error: cannot read {marker}: {err.strerror}", file=sys.stderr)
        return False
    if not is_regular_file:
        print(f"kept {marker}: it is not a regular file")
        return True
    return _remove_file(marker)


def _remove_file(path: Path) -> bool:
    """Remove a file (or a link, even a dangling one) if it is there, saying so; report a failure and return False."""
    try:
        path.unlink()
    except FileNotFoundError:
        return True
    except OSError as err:
        print(f"error: cannot remove {path}: {err.strerror}", file=sys.stderr)
        return False
    print(f"removed {path}")
    return True


def _remove_folder_if_empty(folder: Path) -> None:
    try:
        folder.rmdir()
    except OSError as err:
        if err.errno not in FOLDER_LEFT_ALONE_ERRNOS:
            print(f"note: cannot remove the empty folder {folder}: {err.strerror}", file=sys.stderr)


def _remove_gnome_shortcut() -> bool:
    """Remove the GNOME shortcut through the helper, which writes nothing unless duotape's shortcut is registered."""
    if shutil.which(GSETTINGS_TOOL) is None:
        return True
    if run_gnome_shortcut(["uninstall"]) != 0:
        print(GNOME_SHORTCUT_KEPT_ERROR, file=sys.stderr)
        return False
    return True


def _remove_launcher_entry(folders: DesktopFolders) -> bool:
    is_removed = _remove_file(folders.desktop_entry)
    if folders.applications_dir.is_dir():
        refresh_desktop_database(folders.applications_dir)
    return is_removed


def _remove_icons(folders: DesktopFolders) -> bool:
    """Remove the icons, retired ones too, then tell a running desktop the theme changed; return whether all went."""
    outcomes = [_remove_file(folders.icon(icon_name)) for icon_name in (*ICON_NAMES, *RETIRED_ICON_NAMES)]
    tell_desktop_the_icon_theme_changed(folders.icon_theme_dir)
    return all(outcomes)


def _remove_control_script() -> bool:
    """Remove the installed OBS control script, then its folders if nothing else is in them."""
    script_home = default_script_home()
    duotape_data_dir = xdg_data_home() / DUOTAPE_FOLDER_NAME
    is_removed = _remove_file(script_home / CONTROL_SCRIPT_NAME)
    _remove_folder_if_empty(script_home)
    _remove_folder_if_empty(duotape_data_dir)
    if duotape_data_dir.exists():
        print(f"kept {duotape_data_dir} (what is left there, such as a whisper.cpp build, is yours to keep or remove)")
    return is_removed


def _purge_config(config_path: Path) -> bool:
    duotape_config_dir = xdg_config_home() / DUOTAPE_FOLDER_NAME
    if config_path.parent != duotape_config_dir:
        # DUOTAPE_CONFIG names a file in a folder of the user's own: only the file is duotape's.
        return _remove_file(config_path)
    if duotape_config_dir.is_symlink():
        # A dotfiles manager's link: what it points to is not duotape's to delete.
        link_target = os.readlink(duotape_config_dir)
        print(f"error: kept {duotape_config_dir}: it is a symbolic link to {link_target}", file=sys.stderr)
        return False
    if not duotape_config_dir.exists():
        return True
    try:
        shutil.rmtree(duotape_config_dir)
    except OSError as err:
        print(f"error: cannot remove {duotape_config_dir}: {err}", file=sys.stderr)
        return False
    print(f"removed {duotape_config_dir}")
    return True


def _collection_backups(collection: Path) -> list[Path]:
    """Return a collection's backups: setup-obs's ``<name>.<date>-<time>.bak`` and OBS's own ``<name>.bak``."""
    backup_prefix = f"{collection.name}."
    return [path for path in collection.parent.glob(BACKUP_SUFFIX_PATTERN) if path.name.startswith(backup_prefix)]


def _remove_obs_meeting_setup(config_path: Path, is_obs_running: Callable[[], bool]) -> bool:
    """Remove OBS's profile and collection from setup-obs, if they are as setup-obs left them and OBS is closed."""
    try:
        settings = load_settings(config_path)
    except ConfigError as err:
        print(f"error: kept OBS's profile and collection, whose names are in the config: {err}", file=sys.stderr)
        return False
    obs_config_dir = default_obs_config_dir()
    meeting_profile = profile_dir(obs_config_dir, settings)
    meeting_collection = collection_file(obs_config_dir, settings)
    names = f"OBS's {settings.obs_profile} profile and {settings.obs_collection} collection"
    if not meeting_profile.exists() and not meeting_collection.exists():
        print(f"no {names} to remove")
        return True
    if is_obs_running():
        print(f"error: kept {names}: close OBS first (it writes them back when it exits)", file=sys.stderr)
        return False
    if not is_meeting_setup_complete(obs_config_dir, settings):
        print(f"error: kept {meeting_profile} and {meeting_collection}: {NOT_FROM_SETUP_OBS_REASON}", file=sys.stderr)
        return False
    collection_files = [meeting_collection, *_collection_backups(meeting_collection)]
    try:
        shutil.rmtree(meeting_profile)
        for collection_copy in collection_files:
            collection_copy.unlink(missing_ok=True)
    except OSError as err:
        print(f"error: cannot remove {names}: {err}", file=sys.stderr)
        return False
    print(f"removed {meeting_profile}")
    print(f"removed {meeting_collection} and its {len(collection_files) - 1} backups")
    return True
