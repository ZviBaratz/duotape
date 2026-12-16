"""``doctor``'s checks of the system around a recording: tool versions, notifications and OBS's recordings folder."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from duotape.config import TranscriberSettings
from duotape.doctor_report import CheckLevel, DoctorCheck, feature_shortcoming
from duotape.fs_utils import is_owned_by_current_user, is_private
from duotape.notifications import is_libnotify_available
from duotape.session_bus_checks import NOTIFICATIONS_BUS_NAME
from duotape.tool_versions import (
    MINIMUM_FFMPEG_FD_PROTOCOL_VERSION,
    MINIMUM_FFMPEG_VERSION,
    MINIMUM_SYSTEMD_VERSION,
    FfmpegVersion,
    read_ffmpeg_version,
    read_systemd_version,
    too_old_systemd_message,
)
from duotape.transcription import MINIMUM_WHISPER_CPP_VERSION, whisper_supports_vad

# Debian and Ubuntu ship libnotify's GObject typelib in a package of its own.
LIBNOTIFY_TYPELIB_PACKAGE = "gir1.2-notify-0.7"
# Full desktops have a notification server built in; a bare window manager needs one of its own.
SERVER_HINT = "start one, such as mako or dunst"
LIBNOTIFY_NOTIFICATIONS_CHECK = "notifications: libnotify, with buttons"
TRANSCRIBER_LABEL = "transcriber"
# How a transcriber line says that transcription is off; `duotape transcribe <file>` still needs what it lacks.
TRANSCRIPTION_OFF_NOTE_TEMPLATE = "off ([transcription] enabled = false); to transcribe: {reason}"
PYGOBJECT_PACKAGES = "python3-gi (Debian, Ubuntu), python3-gobject (Fedora) or python-gobject (Arch)"
# A pipx environment cannot see the system's PyGObject, and pipx refuses a plain install over an existing one.
PIPX_REINSTALL_ADVICE = (
    "if you installed duotape with pipx, reinstall it on the system's Python: "
    "pipx install --force --system-site-packages --python /usr/bin/python3 duotape"
)


@dataclass(frozen=True)
class SystemReaders:
    """How ``doctor`` reads the system; tests pass stand-ins."""

    read_systemd_version: Callable[[], int | None] = read_systemd_version
    read_ffmpeg_version: Callable[[], FfmpegVersion | None] = read_ffmpeg_version
    whisper_supports_vad: Callable[[TranscriberSettings], bool | None] = whisper_supports_vad
    is_libnotify_available: Callable[[], bool] = is_libnotify_available


def check_pygobject(is_available: bool, python_executable: str) -> DoctorCheck:
    """Fail when ``python_executable`` cannot import PyGObject, which the tray, notifications and session bus need.

    Parameters
    ----------
    is_available
        Whether PyGObject can be imported.
    python_executable
        The interpreter that ran duotape, named in the failure so the user knows which one lacks PyGObject.

    Returns
    -------
    DoctorCheck
        OK when PyGObject imports; otherwise a failure naming the packages to install.
    """
    if is_available:
        return DoctorCheck(CheckLevel.OK, "PyGObject (gi)")
    problem = f"{python_executable} cannot import gi, so duotape cannot record or show its tray and notifications"
    install_advice = f"install {PYGOBJECT_PACKAGES}"
    return DoctorCheck(CheckLevel.FAIL, f"PyGObject: {problem}; {install_advice}; {PIPX_REINSTALL_ADVICE}")


def check_systemd(installed_version: int | None) -> DoctorCheck:
    """Fail below the systemd version duotape's units need; warn when the version cannot be read."""
    if installed_version is None:
        return DoctorCheck(
            CheckLevel.WARN, f"systemd: 'systemctl --version' gave no version; duotape needs {MINIMUM_SYSTEMD_VERSION}"
        )
    if installed_version < MINIMUM_SYSTEMD_VERSION:
        return DoctorCheck(CheckLevel.FAIL, f"systemd: {too_old_systemd_message(installed_version)}")
    return DoctorCheck(CheckLevel.OK, f"systemd {installed_version}")


def check_ffmpeg(installed_version: FfmpegVersion | None) -> DoctorCheck:
    """Fail without ffmpeg's fd: protocol; warn below the version duotape is tested with, or an unreadable one."""
    minimum = ".".join(str(part) for part in MINIMUM_FFMPEG_VERSION)
    fd_protocol_minimum = ".".join(str(part) for part in MINIMUM_FFMPEG_FD_PROTOCOL_VERSION)
    if installed_version is None:
        return DoctorCheck(
            CheckLevel.WARN, f"ffmpeg: 'ffmpeg -version' names no release; duotape expects {minimum} or later"
        )
    installed = ".".join(str(part) for part in installed_version)
    if installed_version < MINIMUM_FFMPEG_FD_PROTOCOL_VERSION:
        return DoctorCheck(
            CheckLevel.FAIL,
            f"ffmpeg {installed}: too old; duotape needs {fd_protocol_minimum} or later (its fd: protocol), and "
            f"expects {minimum}",
        )
    if installed_version < MINIMUM_FFMPEG_VERSION:
        return DoctorCheck(CheckLevel.WARN, f"ffmpeg {installed}: untested; duotape expects {minimum} or later")
    return DoctorCheck(CheckLevel.OK, f"ffmpeg {installed}")


def check_whisper_vad(supports_vad: bool | None, whisper_cli: Path, *, is_transcription_off: bool) -> list[DoctorCheck]:
    """Report a whisper.cpp too old for voice activity detection; say nothing when it cannot be asked.

    A whisper.cpp that is missing or cannot be run is reported by the transcriber check.

    Parameters
    ----------
    supports_vad
        Whether whisper.cpp has ``--vad``, or None when that could not be found out.
    whisper_cli
        The ``whisper-cli`` binary.
    is_transcription_off
        Whether ``[transcription] enabled = false``. A whisper.cpp without ``--vad`` is then an OK line that keeps
        the reason, instead of a warning.

    Returns
    -------
    list[DoctorCheck]
        One line when whisper.cpp lacks ``--vad``, else none.
    """
    if supports_vad is not False:
        return []
    reason = (
        f"{whisper_cli} has no --vad option (voice activity detection); update whisper.cpp to "
        f"{MINIMUM_WHISPER_CPP_VERSION} or later"
    )
    off_note_template = TRANSCRIPTION_OFF_NOTE_TEMPLATE if is_transcription_off else None
    return [feature_shortcoming(TRANSCRIBER_LABEL, reason, off_note_template=off_note_template)]


def check_notifications(
    *, has_libnotify: bool, has_notify_send: bool, has_notification_server: bool, has_tray: bool
) -> DoctorCheck:
    """Report how duotape can show a recording; fail when neither a notification nor the tray can.

    Parameters
    ----------
    has_libnotify, has_notify_send
        Whether duotape can send a notification: through libnotify's typelib, or the ``notify-send`` command.
    has_notification_server
        Whether anything on the session bus shows notifications, running or installed to start on demand.
    has_tray
        Whether a tray shows duotape's icon.
    """
    if not has_notification_server:
        server_missing = f"no notification server ({NOTIFICATIONS_BUS_NAME}) is running or installed"
        if has_tray:
            return DoctorCheck(
                CheckLevel.WARN,
                f"notifications: {server_missing}, so only the tray icon shows a recording and a crash goes "
                f"unreported; {SERVER_HINT}",
            )
        return DoctorCheck(
            CheckLevel.FAIL,
            f"notifications: {server_missing}, and there is no tray: nothing would show that a recording is running; "
            f"{SERVER_HINT}",
        )
    install_hint = f"install libnotify's GObject typelib ({LIBNOTIFY_TYPELIB_PACKAGE} on Debian and Ubuntu)"
    if has_libnotify:
        return DoctorCheck(CheckLevel.OK, LIBNOTIFY_NOTIFICATIONS_CHECK)
    if has_notify_send:
        return DoctorCheck(
            CheckLevel.WARN,
            f"notifications: notify-send only, without buttons, and a notification cannot be replaced; {install_hint}",
        )
    if has_tray:
        return DoctorCheck(
            CheckLevel.WARN,
            f"notifications: none, so only the tray icon shows a recording and a crash goes unreported; {install_hint}",
        )
    return DoctorCheck(
        CheckLevel.FAIL,
        f"notifications: none, and no tray: nothing would show that a recording is running; {install_hint}",
    )


def check_obs_recordings_dir(obs_recordings_dir: Path | None, recordings_dir: Path) -> list[DoctorCheck]:
    """Warn when the Meeting profile saves OBS's video outside the recordings folder; nothing without a profile.

    A folder that is not there is left to the video line, which says that video cannot be recorded.
    """
    if obs_recordings_dir is None or obs_recordings_dir == recordings_dir:
        return []
    if not os.path.isdir(obs_recordings_dir):
        return []
    return [
        DoctorCheck(
            CheckLevel.WARN,
            f"video: OBS saves to {obs_recordings_dir} before the file is moved to {recordings_dir}; run "
            "'duotape setup-obs' again",
        )
    ]


def check_recordings_dir_privacy(recordings_dir: Path) -> list[DoctorCheck]:
    """Check that the recordings folder is the user's own and private; nothing when it is not created yet.

    It fails when another user owns it, since a recording cannot start there, and warns when others may read it.
    """
    try:
        if is_private(recordings_dir):
            return []
        is_own_folder = is_owned_by_current_user(recordings_dir)
    except FileNotFoundError:
        return []
    except OSError as err:  # a part of the path is a regular file, or cannot be searched
        return [DoctorCheck(CheckLevel.FAIL, f"recordings folder: {recordings_dir} cannot be used: {err.strerror}")]
    if not is_own_folder:
        return [
            DoctorCheck(
                CheckLevel.FAIL,
                f"recordings folder: {recordings_dir} belongs to another user, so a recording cannot start there; "
                "choose another [recording] folder",
            )
        ]
    return [
        DoctorCheck(
            CheckLevel.WARN,
            f"recordings folder: {recordings_dir} is not private, so other users of this computer may read it. A "
            "recording makes it private, unless its filesystem has no Unix permissions (FAT, exFAT, a network "
            "share); then keep recordings elsewhere",
        )
    ]
