"""Add duotape's desktop integration for the current user: the launcher entry, the icons and a default config.

``duotape install-desktop`` runs ``install_desktop``; ``desktop_uninstall`` takes it all away again. It follows the
XDG folders, so a test or a trial install points ``XDG_DATA_HOME`` and ``XDG_CONFIG_HOME`` elsewhere, and it writes
nothing outside them. It needs no login session, since an install may run over ssh: it reports on stdout and fails
with ``DesktopInstallError``, never through a notification.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from duotape.config import (
    DEFAULT_CONFIG_TEMPLATE,
    VIDEO_MODE,
    ConfigError,
    default_config_path,
    load_settings,
    xdg_data_home,
)
from duotape.desktop_entry import DesktopEntryError, render_desktop_entry
from duotape.fs_utils import PRIVATE_FILE_MODE, atomic_write_text, ensure_private_dir
from duotape.package_data import DESKTOP_ENTRY_TEMPLATE, GNOME_SHORTCUT_SCRIPT, ICON_NAMES, icon_file

DESKTOP_ENTRY_FILE_NAME = "duotape.desktop"
DESKTOP_DATABASE_TOOL = "update-desktop-database"
# The GNOME helper is run through its interpreter: an installed package need not keep a data file's executable bit.
SHELL_PROGRAM = "bash"
# What the install report's config line says of the config file, after its path.
NEW_CONFIG_NOTE = "new; it works as it is with the README's whisper.cpp steps"
KEPT_CONFIG_NOTE = "kept as it is"
LANGUAGES_CHANGED_HINT = "After changing [launcher] languages, run duotape install-desktop again."
NEXT_STEPS = """
Next:
  duotape doctor                  check devices, OBS, the transcriber and the tray
  duotape setup-obs               only for screen video (close OBS first)
  duotape gnome-shortcut install  the GNOME keyboard shortcut (other desktops: see the README)"""


class DesktopInstallError(RuntimeError):
    """Raised when the desktop integration cannot be installed; the steps after the one that failed do not run."""


@dataclass(frozen=True)
class DesktopFolders:
    """Where the launcher entry and the icons are installed.

    Attributes
    ----------
    applications_dir
        ``$XDG_DATA_HOME/applications``, which the desktop's launcher reads.
    icons_dir
        ``$XDG_DATA_HOME/icons/hicolor/scalable/apps``, where the icon theme finds scalable application icons.
    icon_theme_dir
        ``$XDG_DATA_HOME/icons/hicolor``, the theme folder whose modification time tells a running desktop to rescan.
    """

    applications_dir: Path
    icons_dir: Path
    icon_theme_dir: Path

    @property
    def desktop_entry(self) -> Path:
        """Return the launcher entry's file, ``duotape.desktop``."""
        return self.applications_dir / DESKTOP_ENTRY_FILE_NAME

    def icon(self, icon_name: str) -> Path:
        """Return where one of the packaged icons is installed."""
        return self.icons_dir / icon_file(icon_name).name


def desktop_folders() -> DesktopFolders:
    """Return the current user's folders for the launcher entry and the icons."""
    data_home = xdg_data_home()
    icon_theme_dir = data_home / "icons" / "hicolor"
    return DesktopFolders(
        applications_dir=data_home / "applications",
        icons_dir=icon_theme_dir / "scalable" / "apps",
        icon_theme_dir=icon_theme_dir,
    )


def tell_desktop_the_icon_theme_changed(icon_theme_dir: Path) -> None:
    """Set the icon theme folder's modification time to now, so that a running desktop rescans it.

    GTK and GNOME Shell reload an icon theme only when its folder's modification time changes, and a file added to or
    removed from ``scalable/apps`` changes only that folder's. This is what ``xdg-icon-resource`` does; it also makes
    a stale ``icon-theme.cache`` in the folder count as out of date.

    A missing folder is ignored: there is nothing to rescan. Any other failure (a folder that belongs to someone else,
    or a file system that refuses) is only reported, as the desktop database's is: the icons are in place, and a
    desktop that was not told finds them at the next login.

    Parameters
    ----------
    icon_theme_dir
        The theme folder, ``$XDG_DATA_HOME/icons/hicolor``.
    """
    try:
        os.utime(icon_theme_dir)
    except FileNotFoundError:
        return
    except OSError as err:
        print(f"note: cannot mark the icon theme {icon_theme_dir} as changed: {err.strerror}", file=sys.stderr)


def install_desktop(launcher: Path) -> None:
    """Install the launcher entry and the icons, and write the default config when there is none.

    Parameters
    ----------
    launcher
        The ``duotape`` command the entry runs.

    Raises
    ------
    DesktopInstallError
        If the config is invalid, or a file cannot be written. The entry is rendered before the icons or the entry
        are written, so an invalid config leaves the previous ones in place.
    """
    folders = desktop_folders()
    config_path = default_config_path()
    is_config_new = _write_default_config_if_missing(config_path)
    entry_text = _render_entry(launcher, config_path)
    _copy_icons(folders)
    _write_entry(folders, entry_text)
    refresh_desktop_database(folders.applications_dir)
    config_note = NEW_CONFIG_NOTE if is_config_new else KEPT_CONFIG_NOTE
    print(f"launcher entry: {folders.desktop_entry} (runs {launcher})")
    print(f"icons:          {folders.icons_dir}")
    print(f"config:         {config_path} ({config_note})")
    print(LANGUAGES_CHANGED_HINT)
    print(NEXT_STEPS)


def _write_default_config_if_missing(config_path: Path) -> bool:
    """Write the commented default config unless a file is there; return whether it was written.

    A folder this has to create is owner-only. One that exists keeps its mode: ``DUOTAPE_CONFIG`` may name a file in
    a folder of the user's own.
    """
    if not config_path.parent.exists():
        try:
            ensure_private_dir(config_path.parent)
        except OSError as err:
            raise DesktopInstallError(f"cannot create the config folder {config_path.parent}: {err}") from err
    try:
        # O_EXCL: a config that appears in the meantime is not overwritten.
        descriptor = os.open(config_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, PRIVATE_FILE_MODE)
    except FileExistsError:
        return False
    except OSError as err:
        raise DesktopInstallError(f"cannot write the default config {config_path}: {err}") from err
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as config_file:
            config_file.write(DEFAULT_CONFIG_TEMPLATE)
    except OSError as err:
        # A half-written config would fail to load later; one that cannot be removed either is left as it is.
        with contextlib.suppress(OSError):
            config_path.unlink(missing_ok=True)
        raise DesktopInstallError(f"cannot write the default config {config_path}: {err}") from err
    return True


def _render_entry(launcher: Path, config_path: Path) -> str:
    """Render the launcher entry, with an action per ``[launcher] languages``, and an audio-only one in video mode."""
    try:
        settings = load_settings(config_path)
    except ConfigError as err:
        raise DesktopInstallError(str(err)) from err
    try:
        template_text = DESKTOP_ENTRY_TEMPLATE.read_text(encoding="utf-8")
    except OSError as err:
        raise DesktopInstallError(f"cannot read the launcher entry's template {DESKTOP_ENTRY_TEMPLATE}: {err}") from err
    try:
        return render_desktop_entry(
            template_text,
            launcher,
            settings.launcher_languages,
            has_audio_only_action=settings.default_mode == VIDEO_MODE,
        )
    except DesktopEntryError as err:
        raise DesktopInstallError(f"cannot render the launcher entry: {err}") from err


def _copy_icons(folders: DesktopFolders) -> None:
    """Copy the icons into the theme, then tell a running desktop the theme changed."""
    try:
        folders.icons_dir.mkdir(parents=True, exist_ok=True)
        for icon_name in ICON_NAMES:
            shutil.copyfile(icon_file(icon_name), folders.icon(icon_name))
    except OSError as err:
        raise DesktopInstallError(f"cannot copy the icons into {folders.icons_dir}: {err}") from err
    tell_desktop_the_icon_theme_changed(folders.icon_theme_dir)


def _write_entry(folders: DesktopFolders, entry_text: str) -> None:
    try:
        folders.applications_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_text(folders.desktop_entry, entry_text)
    except OSError as err:
        raise DesktopInstallError(f"cannot write the launcher entry {folders.desktop_entry}: {err}") from err


def refresh_desktop_database(applications_dir: Path) -> None:
    """Run ``update-desktop-database`` on the folder, when it is installed; a failure is only reported.

    The entry works without it: the database maps file types to applications, and the entry claims none.
    """
    tool = shutil.which(DESKTOP_DATABASE_TOOL)
    if tool is None:
        return
    try:
        completed = subprocess.run([tool, "-q", str(applications_dir)], capture_output=True, text=True, check=False)
    except OSError as err:
        print(f"note: {DESKTOP_DATABASE_TOOL} could not run: {err}", file=sys.stderr)
        return
    if completed.returncode != 0:
        print(f"note: {DESKTOP_DATABASE_TOOL} failed: {completed.stderr.strip()}", file=sys.stderr)


def run_gnome_shortcut(arguments: Sequence[str]) -> int:
    """Run the packaged GNOME shortcut helper with ``arguments``; return its exit code.

    Its output goes straight to this process's stdout and stderr.
    """
    # The helper writes to the same stdout, so what was printed before it must come out first.
    sys.stdout.flush()
    try:
        completed = subprocess.run([SHELL_PROGRAM, str(GNOME_SHORTCUT_SCRIPT), *arguments], check=False)
    except OSError as err:
        print(f"duotape: cannot run {SHELL_PROGRAM} for the GNOME shortcut helper: {err}", file=sys.stderr)
        return 1
    return completed.returncode
