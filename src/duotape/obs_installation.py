"""What duotape needs to know about the OBS Studio installed on this machine.

It only reads: ``/proc`` for a running OBS, ``obs --version`` (which prints and exits without opening OBS), OBS's
translation files for its tray menu's labels, whether OBS has been started once (its settings files), and whether a
Flatpak or Snap OBS is installed.

duotape needs the distribution's own OBS: it runs ``obs``, writes ``~/.config/obs-studio`` and shares files under
``$XDG_RUNTIME_DIR``, none of which a sandboxed OBS can see.
"""

from __future__ import annotations

import configparser
import re
import shutil
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from duotape.config import xdg_data_home

PROC_DIR = Path("/proc")
PROCESS_NAME_FILE = "comm"
# The OBS binary's process name, and the one NixOS gives it behind its wrapper script.
OBS_PROCESS_NAMES = ("obs", ".obs-wrapped")
OBS_COMMAND = "obs"
OBS_VERSION_COMMAND = (OBS_COMMAND, "--version")
OBS_VERSION_TIMEOUT_S = 10
OBS_VERSION_PATTERN = re.compile(r"OBS Studio - (\d+)\.(\d+)(?:\.(\d+))?")
# Hybrid MP4, the crash-safe format duotape records in, came with OBS 30.2.
MINIMUM_OBS_VERSION = (30, 2)
FLATPAK_APP_ID = "com.obsproject.Studio"
SYSTEM_FLATPAK_APPS_DIR = Path("/var/lib/flatpak/app")
SNAP_OBS_COMMAND = Path("/snap/bin/obs-studio")
FLATPAK = "Flatpak"
SNAP = "Snap"
# OBS's translations, relative to the prefix its executable is installed under (/usr/bin/obs -> /usr).
LOCALE_DIR_IN_PREFIX = Path("share") / "obs" / "obs-studio" / "locale"
LOCALE_FILE_GLOB = "*.ini"
# The keys of the tray menu item that toggles the main window, in every language file.
TRAY_LABEL_PATTERN = re.compile(r'^Basic\.SystemTray\.(Show|Hide)="(.*)"\s*$', re.MULTILINE)
SHOW_LABEL_KEY = "Show"
# OBS opens its setup wizard on a start that finds neither its first-run flag (user.ini from OBS 31, global.ini
# before) nor the version it last ran as (global.ini).
USER_SETTINGS_FILE_NAME = "user.ini"
APP_SETTINGS_FILE_NAME = "global.ini"
GENERAL_SECTION = "General"
FIRST_RUN_KEY = "FirstRun"
LAST_VERSION_KEY = "LastVersion"
OBS_TRUE = "true"
OBS_NOT_INSTALLED_PROBLEM = "OBS Studio is not installed"

ObsVersion = tuple[int, int, int]
RunCommand = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class TrayLabels:
    """The labels OBS's tray menu gives the item that shows or hides its main window, in the languages read.

    Attributes
    ----------
    show
        The labels of the item while the window is hidden.
    hide
        The labels of the item while the window is shown.
    """

    show: frozenset[str]
    hide: frozenset[str]


ENGLISH_TRAY_LABELS = TrayLabels(show=frozenset({"Show"}), hide=frozenset({"Hide"}))


def find_obs_process_ids(proc_dir: Path = PROC_DIR) -> list[int]:
    """Return the process IDs of every running OBS, of any user, in ascending order.

    Parameters
    ----------
    proc_dir
        The process table to read (``/proc``; replaced in tests).

    Returns
    -------
    list[int]
        The processes whose name is exactly OBS's; its helper processes are not included.
    """
    process_ids = []
    for process_dir in proc_dir.iterdir():
        if not process_dir.name.isdigit():
            continue
        try:
            process_name = (process_dir / PROCESS_NAME_FILE).read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            # The process ended while the table was read.
            continue
        if process_name in OBS_PROCESS_NAMES:
            process_ids.append(int(process_dir.name))
    return sorted(process_ids)


def is_obs_running(proc_dir: Path = PROC_DIR) -> bool:
    """Return whether an OBS process is running, of any user (``proc_dir`` is replaced in tests)."""
    return bool(find_obs_process_ids(proc_dir))


def parse_obs_version(output: str) -> ObsVersion | None:
    """Return the version ``obs --version`` printed (``OBS Studio - 32.1.0-0ubuntu3``), or None."""
    version_match = OBS_VERSION_PATTERN.search(output)
    if version_match is None:
        return None
    major, minor, micro = version_match.groups()
    return int(major), int(minor), int(micro or 0)


def read_obs_version(run: RunCommand = subprocess.run) -> ObsVersion | None:
    """Return the installed OBS's version, or None when ``obs --version`` is missing, fails, hangs or is unreadable."""
    try:
        finished = run(
            list(OBS_VERSION_COMMAND), capture_output=True, text=True, timeout=OBS_VERSION_TIMEOUT_S, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_obs_version(finished.stdout) if finished.returncode == 0 else None


def format_obs_version(version: ObsVersion | tuple[int, int]) -> str:
    """Return a version as OBS writes it, e.g. ``32.1.0``."""
    return ".".join(str(part) for part in version)


def default_flatpak_apps_dirs() -> tuple[Path, ...]:
    """Return where Flatpak installs applications: system-wide, and for this user."""
    return SYSTEM_FLATPAK_APPS_DIR, xdg_data_home() / "flatpak" / "app"


def find_sandboxed_obs(
    flatpak_apps_dirs: Sequence[Path] | None = None, snap_command: Path = SNAP_OBS_COMMAND
) -> str | None:
    """Return "Flatpak" or "Snap" when OBS is installed that way, else None; no ``flatpak`` command is run.

    Parameters
    ----------
    flatpak_apps_dirs
        The folders Flatpak installs applications in (the system's and the user's by default).
    snap_command
        The command a Snap OBS puts on the path.

    Returns
    -------
    str | None
        How the sandboxed OBS is installed, or None.
    """
    apps_dirs = default_flatpak_apps_dirs() if flatpak_apps_dirs is None else flatpak_apps_dirs
    if any((apps_dir / FLATPAK_APP_ID).exists() for apps_dir in apps_dirs):
        return FLATPAK
    if snap_command.exists():
        return SNAP
    return None


def installation_problem(
    *,
    which: Callable[[str], str | None] = shutil.which,
    read_version: Callable[[], ObsVersion | None] = read_obs_version,
    find_sandboxed: Callable[[], str | None] = find_sandboxed_obs,
) -> str | None:
    """Return why the installed OBS cannot record video for duotape, or None when it can.

    Parameters
    ----------
    which
        Finds a command on ``PATH``.
    read_version
        Reads the installed OBS's version.
    find_sandboxed
        Says whether a Flatpak or Snap OBS is installed.

    Returns
    -------
    str | None
        A reason the user can act on. An unreadable version is not one: it is reported by ``doctor`` instead.
    """
    if which(OBS_COMMAND) is None:
        sandbox = find_sandboxed()
        if sandbox is not None:
            return f"OBS Studio from {sandbox} is not supported: install your distribution's OBS package"
        return OBS_NOT_INSTALLED_PROBLEM
    version = read_version()
    if version is not None and version[:2] < MINIMUM_OBS_VERSION:
        installed_version = format_obs_version(version)
        minimum_version = format_obs_version(MINIMUM_OBS_VERSION)
        return f"OBS Studio {installed_version} is too old: video needs {minimum_version} or later, for Hybrid MP4"
    return None


def find_obs_locale_dir(which: Callable[[str], str | None] = shutil.which) -> Path | None:
    """Return the folder of OBS's translation files, next to its executable, or None when there is none."""
    executable = which(OBS_COMMAND)
    if executable is None:
        return None
    prefix = Path(executable).resolve().parent.parent
    locale_dir = prefix / LOCALE_DIR_IN_PREFIX
    return locale_dir if locale_dir.is_dir() else None


def read_tray_labels(locale_dir: Path | None) -> TrayLabels:
    """Return the show and hide labels of OBS's tray menu in every language it ships, and always in English.

    Every language is read, so duotape does not have to find out which one OBS uses.

    Parameters
    ----------
    locale_dir
        The folder of OBS's translation files, or None.

    Returns
    -------
    TrayLabels
        The labels; the English ones alone when the files cannot be read.
    """
    show_labels = set(ENGLISH_TRAY_LABELS.show)
    hide_labels = set(ENGLISH_TRAY_LABELS.hide)
    if locale_dir is None:
        return ENGLISH_TRAY_LABELS
    try:
        locale_files = sorted(locale_dir.glob(LOCALE_FILE_GLOB))
    except OSError:
        return ENGLISH_TRAY_LABELS
    for locale_file in locale_files:
        try:
            locale_text = locale_file.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for label_key, label in TRAY_LABEL_PATTERN.findall(locale_text):
            (show_labels if label_key == SHOW_LABEL_KEY else hide_labels).add(label)
    return TrayLabels(show=frozenset(show_labels), hide=frozenset(hide_labels))


def _read_general_settings(settings_file: Path) -> dict[str, str]:
    """Return the ``[General]`` keys of one of OBS's settings files; none when it is missing or unreadable."""
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    try:
        # utf-8-sig: OBS also reads a file that starts with a byte-order mark.
        parser.read_string(settings_file.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, configparser.Error):
        return {}
    return dict(parser[GENERAL_SECTION]) if parser.has_section(GENERAL_SECTION) else {}


def _is_obs_true(value: str | None) -> bool:
    """Return whether OBS reads a settings value as true: "true" in any case, or a non-zero number."""
    if value is None:
        return False
    value = value.strip()
    if value.lower() == OBS_TRUE:
        return True
    try:
        return int(value) != 0
    except ValueError:
        return False


def has_obs_started_once(config_dir: Path) -> bool:
    """Return whether OBS has started once on this configuration folder, so it will not open its setup wizard again.

    The wizard's Apply rewrites the profile in use, so duotape's Meeting profile must never be in use at OBS's
    first start.

    Parameters
    ----------
    config_dir
        OBS's configuration folder.

    Returns
    -------
    bool
        True when OBS recorded its first start (``FirstRun``) or the version it last ran as (``LastVersion``).
    """
    user_settings = _read_general_settings(config_dir / USER_SETTINGS_FILE_NAME)
    app_settings = _read_general_settings(config_dir / APP_SETTINGS_FILE_NAME)
    has_first_run_flag = any(_is_obs_true(settings.get(FIRST_RUN_KEY)) for settings in (user_settings, app_settings))
    return has_first_run_flag or LAST_VERSION_KEY in app_settings
