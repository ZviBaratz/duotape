"""The tray resident's logic: one idle icon that starts recordings, and steps aside while a session owns the tray.

Visibility follows the session unit's state only (``on_session_state``); ``status.json`` is read for text and for
"Open the last recording", never to decide whether to show. Everything with a side effect goes through
``ResidentDependencies``, so this module needs no PyGObject and runs under fakes.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Protocol

from duotape.config import AUDIO_MODE, VIDEO_MODE, ConfigError, Settings
from duotape.package_data import ICON_IDLE, ICON_WARNING, ICON_WORKING
from duotape.recent_recordings import list_recent_meetings
from duotape.session_state import SessionStatus
from duotape.systemd_units import SESSION_PRESENT_STATES
from duotape.transcription_phase import TranscriptionPhase, TranscriptionProgress
from duotape.tray_menu import (
    OPEN_LAST_RECORDING_ITEM_ID,
    OPEN_RECORDINGS_ITEM_ID,
    QUIT_ITEM_ID,
    START_CONFIGURED_ITEM_ID,
    START_OTHER_ITEM_ID,
    MeetingItemIds,
    MenuItem,
    RecentTarget,
    idle_menu,
    recent_recordings_item,
)

LOGGER = logging.getLogger(__name__)

TRAY_HOST_WAIT_S = 20
NO_TRAY_BUTTON_WAIT_S = 120
INSTALLATION_CHECK_INTERVAL_S = 60
# A launcher found missing is taken as uninstalled only when a second read this much later agrees: ``pipx upgrade`` and
# ``pipx reinstall`` remove it for a moment before they write the new one.
LAUNCHER_GONE_CONFIRM_S = 10

NO_TRAY_NOTICE_KEY = "tray-needed"
NO_TRAY_SUMMARY = "duotape needs a tray icon area"
NO_TRAY_BODY = (
    "On GNOME, turn on the AppIndicator extension (see 'No tray icon' in the README). "
    "Until then, use duotape's right-click menu in the app grid, or your duotape key."
)
START_RECORDING_ACTION_ID = "start-recording"
START_RECORDING_BUTTON_LABEL = "Start recording"
UNINSTALLED_NOTICE_KEY = "tray-uninstalled"
UNINSTALLED_SUMMARY = "duotape was uninstalled"
UNINSTALLED_BODY = "Its tray icon is closing."
RECORDINGS_FOLDER_NOTICE_KEY = "recordings-folder"
RECORDINGS_FOLDER_FAILED_SUMMARY = "Cannot open the recordings folder"

IDLE_STATUS_LINE = "Not recording"
IDLE_TOOLTIP = "duotape: not recording"
WAITING_TOOLTIP = "duotape: a transcript waits for the call to end"
MAKING_TOOLTIP = "duotape: making a transcript…"
WAITING_STATUS_WITHOUT_TIME = "A transcript waits for the call to end"
MAKING_STATUS_WITHOUT_TIME = "Making a transcript…"
# What the OBS check (``obs_setup.is_meeting_setup_complete``) raises on a scene collection it cannot read, or of
# another shape than OBS writes: the resident takes OBS as not set up, and offers audio only.
OBS_CHECK_ERRORS = (OSError, ValueError, AttributeError, TypeError)


class ResidentTray(Protocol):
    """What the resident needs of its tray icon (``tray.TrayIcon``)."""

    def show(self) -> bool:
        """Show the icon; return whether a tray host shows it now."""
        ...

    def hide(self) -> None:
        """Take the icon off the bus."""

    def set_state(self, icon_name: str, tooltip: str, menu: Sequence[MenuItem]) -> None:
        """Draw the icon, its tooltip and its menu."""


class ResidentNotifier(Protocol):
    """What the resident needs of the notifier (``notifications.Notifier``)."""

    def show(
        self,
        key: str,
        summary: str,
        body: str,
        *,
        icon: str = ...,
        actions: Sequence[tuple[str, str]] = ...,
        on_action: Callable[[str], None] | None = ...,
    ) -> None:
        """Show a notification under ``key``, with an icon and buttons when given."""

    def can_show_buttons(self) -> bool:
        """Return whether the server shows buttons."""
        ...

    def close(self, key: str) -> None:
        """Close the notification under ``key``."""


@dataclass
class ResidentDependencies:
    """Every side effect of the resident.

    ``make_tray`` takes ``(on_menu_item, on_host_lost, on_host_returned, refresh_menu)``. ``installation_fingerprint``
    returns None when the launcher is gone (the resident reads it again before it believes that).
    ``call_later(delay_s, callback)`` has no cancel: callbacks check state.
    ``is_obs_set_up`` may raise one of ``OBS_CHECK_ERRORS``; OBS then counts as not set up.
    ``open_file`` opens a meeting's file with its default application (``file_opener.open_file``), and logs one it
    cannot open.
    ``start_catch_up`` starts the catch-up of missed work in its own unit
    (``catch_up_unit.build_catch_up_run_command``) without waiting for it; the resident starts it once, as it starts.
    """

    load_settings: Callable[[], Settings]
    read_status: Callable[[], SessionStatus | None]
    is_obs_set_up: Callable[[Settings], bool]
    make_tray: Callable[
        [Callable[[int], None], Callable[[], None], Callable[[], None], Callable[[], Sequence[MenuItem]]], ResidentTray
    ]
    notifier: ResidentNotifier
    start_recording: Callable[[str], None]
    open_folder: Callable[[Path], None]
    open_file: Callable[[Path], None]
    make_private_folder: Callable[[Path], object]
    read_transcriptions: Callable[[], list[TranscriptionProgress]]
    installation_fingerprint: Callable[[], tuple[int, int] | None]
    # Replaces the process, so it returns only when the exec failed (the caller logs it and carries on).
    re_execute: Callable[[], None]
    quit: Callable[[int], None]
    call_later: Callable[[float, Callable[[], None]], Any]
    start_catch_up: Callable[[], None]


def available_start_modes(default_mode: str, is_obs_set_up: bool) -> tuple[str, ...]:
    """Return the modes a start can be offered for, the configured one first.

    Video is offered only when OBS is set up; without it the only mode is audio.
    """
    if not is_obs_set_up:
        return (AUDIO_MODE,)
    if default_mode == VIDEO_MODE:
        return (VIDEO_MODE, AUDIO_MODE)
    return (AUDIO_MODE, VIDEO_MODE)


def _pick_progress(transcriptions: Sequence[TranscriptionProgress]) -> TranscriptionProgress | None:
    """Return the transcription to speak of: a making one wins over waiting ones, then the first in the list."""
    for wanted_phase in (TranscriptionPhase.MAKING, TranscriptionPhase.WAITING):
        for progress in transcriptions:
            if progress.phase == wanted_phase:
                return progress
    return None


def _describe_progress(progress: TranscriptionProgress) -> tuple[str, str]:
    """Return ``(status line, tooltip)`` for a transcription's progress."""
    started = progress.recording_started
    if progress.phase == TranscriptionPhase.MAKING:
        line = f"Making the transcript of {started}…" if started else MAKING_STATUS_WITHOUT_TIME
        return line, MAKING_TOOLTIP
    line = f"The transcript of {started} waits for the call to end" if started else WAITING_STATUS_WITHOUT_TIME
    return line, WAITING_TOOLTIP


@dataclass(frozen=True)
class _Look:
    """What the icon shows: the status line (the menu's first item), the icon's name and its tooltip."""

    status_line: str
    icon_name: str
    tooltip: str


class TrayResident:
    """The resident: shows the idle icon unless a session unit exists, and starts recordings from its menu."""

    def __init__(self, dependencies: ResidentDependencies) -> None:
        self._deps = dependencies
        self._is_shown = False
        self._is_host_showing = False
        # Bumped at every hide and every new wait, so an old timer sees it is stale and does nothing.
        self._wait_generation = 0
        self._is_notice_open = False
        self._first_fingerprint: tuple[int, int] | None = None
        self._is_installation_changed = False
        self._last_config_error_text = ""
        self._last_obs_check_error_text = ""
        self._last_recent_recordings_error_text = ""
        # Each meeting keeps its menu ids for the resident's life, and the targets are those of the menu built last,
        # so a click on an older layout still opens the meeting it showed, while that meeting is still listed.
        self._meeting_item_ids = MeetingItemIds()
        self._recent_targets: dict[int, RecentTarget] = {}
        # Built last: a tray may call back as soon as it exists (a host asking for the menu), and the callbacks read
        # every field above.
        self._tray: ResidentTray = dependencies.make_tray(
            self.on_menu_item, self.on_host_lost, self.on_host_returned, self.menu
        )

    def start(self, session_state: str) -> None:
        """Take the first fingerprint, schedule the installation checks, show unless a session exists, catch up.

        Only the show made here runs the no-tray path (wait, notice, quit); a later show finding no tray stays
        silent, because a tray that goes away (a screen lock) must never end the resident. The catch-up of missed
        work starts last, whatever the session's state: it waits for a save under way, and leaves a running
        recording's work to the catch-up that recording's save starts.

        Parameters
        ----------
        session_state
            The session unit's ActiveState, read before anything is shown.
        """
        self._first_fingerprint = self._deps.installation_fingerprint()
        self._deps.call_later(INSTALLATION_CHECK_INTERVAL_S, self.check_installation)
        self._apply_session_state(session_state, is_start=True)
        self._start_the_catch_up()

    def _start_the_catch_up(self) -> None:
        """Start the catch-up of missed work; one that cannot start is logged, and the resident goes on as it was."""
        try:
            self._deps.start_catch_up()
        except Exception:  # noqa: BLE001  (fault isolation: the catch-up must never cost the tray app its start)
            LOGGER.exception("could not start the catch-up of missed work")

    def on_session_state(self, state: str) -> None:
        """Hide while the session unit is activating, active or deactivating; otherwise show and draw.

        Repeating a state is harmless: a repeated showing state only redraws (never a second ``show()``, which would
        take a new bus name), and a repeated present state while hidden does nothing.

        Parameters
        ----------
        state
            The session unit's ActiveState.
        """
        self._apply_session_state(state, is_start=False)

    def on_transcriptions_changed(self) -> None:
        """Draw again when a transcription's phase changed."""
        if self._is_shown:
            self._draw()

    def on_host_lost(self) -> None:
        """Log that the tray went away; the resident never quits for it."""
        LOGGER.info("the tray went away; the resident stays")
        self._is_host_showing = False

    def on_host_returned(self) -> None:
        """Draw the current state again now a tray shows the icon, and drop the no-tray notice."""
        if not self._is_shown:
            LOGGER.debug("ignoring a returned tray while hidden")
            return
        self._is_host_showing = True
        self._wait_generation += 1
        self._close_no_tray_notice()
        self._draw()

    def menu(self) -> list[MenuItem]:
        """Return the idle menu, built from the current config, status and transcriptions."""
        return self._build_menu(self._current_look())

    def on_menu_item(self, item_id: int) -> None:
        """Act on a menu item; unknown ids, and every id while hidden, do nothing.

        Parameters
        ----------
        item_id
            The clicked item's id.
        """
        if not self._is_shown:
            LOGGER.debug("ignoring menu item %d while hidden", item_id)
            return
        if item_id in (START_CONFIGURED_ITEM_ID, START_OTHER_ITEM_ID):
            self._start_from_menu(item_id)
        elif item_id == OPEN_LAST_RECORDING_ITEM_ID:
            folder = self._last_recording_folder()
            if folder is not None:
                self._deps.open_folder(folder)
        elif item_id == OPEN_RECORDINGS_ITEM_ID:
            self._open_recordings_folder()
        elif item_id == QUIT_ITEM_ID:
            self._deps.quit(0)
        elif item_id in self._recent_targets:
            self._open_recent_target(self._recent_targets[item_id])

    def _open_recent_target(self, target: RecentTarget) -> None:
        """Open a meeting's file or folder from "Recent recordings"; one deleted since the menu was built is logged.

        Parameters
        ----------
        target
            The file or folder the clicked item names.
        """
        if not target.is_folder:
            self._deps.open_file(target.path)  # logs a file it cannot open, a link included
            return
        # os.path rather than Path: a folder that cannot be looked at reads as absent, not as an error.
        if not os.path.isdir(target.path):
            LOGGER.warning("the meeting folder %s is gone; nothing to open", target.path)
            return
        self._deps.open_folder(target.path)

    def _open_recordings_folder(self) -> None:
        """Make the recordings folder (owner-only) if needed and open it.

        A folder that cannot be made private, such as one on a FAT drive that refuses the chmod, is logged and still
        opened when it is there; one that cannot be made at all is named in a notice, with the system's reason. The
        click arrives in a main-loop callback, where a raised error would reach nobody.
        """
        recordings_dir = self._settings_or_defaults().recordings_dir
        try:
            self._deps.make_private_folder(recordings_dir)
        except OSError as err:
            LOGGER.warning("cannot create the recordings folder %s or make it private: %s", recordings_dir, err)
            # os.path rather than Path: a folder that cannot be looked at reads as absent, not as another error.
            if not os.path.isdir(recordings_dir):
                self._say_the_recordings_folder_cannot_be_made(recordings_dir, err)
                return
        self._deps.open_folder(recordings_dir)

    def _say_the_recordings_folder_cannot_be_made(self, recordings_dir: Path, error: OSError) -> None:
        """Show that the recordings folder could not be created, and the system's reason, such as "Permission denied".

        Parameters
        ----------
        recordings_dir
            The folder that is not there.
        error
            Why creating it failed.
        """
        reason = error.strerror or str(error)
        body = f"Could not create {recordings_dir}: {reason}."
        notifier = self._deps.notifier
        notifier.show(RECORDINGS_FOLDER_NOTICE_KEY, RECORDINGS_FOLDER_FAILED_SUMMARY, body, icon=ICON_WARNING)

    def check_installation(self) -> None:
        """Compare the installation with the one at start: re-execute when changed and idle; read a gone launcher again.

        A launcher found missing is read again ``LAUNCHER_GONE_CONFIRM_S`` later (``confirm_launcher_gone``), which
        quits or takes it for an upgrade; the next check is scheduled only once the launcher is there.
        """
        fingerprint = self._deps.installation_fingerprint()
        if fingerprint is None:
            self._deps.call_later(LAUNCHER_GONE_CONFIRM_S, self.confirm_launcher_gone)
            return
        self._deps.call_later(INSTALLATION_CHECK_INTERVAL_S, self.check_installation)
        if fingerprint != self._first_fingerprint:
            self._on_installation_changed()

    def confirm_launcher_gone(self) -> None:
        """Read the installation again after a missing launcher: still gone, say so and quit; back, take an upgrade.

        A launcher that went and came back was replaced, whatever the package file says, so the resident re-executes
        as for an upgrade.
        """
        if self._deps.installation_fingerprint() is None:
            self._deps.notifier.show(UNINSTALLED_NOTICE_KEY, UNINSTALLED_SUMMARY, UNINSTALLED_BODY)
            self._deps.quit(0)
            return
        LOGGER.info("the launcher is back after a moment away: taking it for an upgrade")
        self._deps.call_later(INSTALLATION_CHECK_INTERVAL_S, self.check_installation)
        self._on_installation_changed()

    def _on_installation_changed(self) -> None:
        """Re-execute now when shown; during a session, right after it ends."""
        if self._is_shown:
            self._re_execute()
        else:
            # A session owns the tray: re-execute right after it ends.
            self._is_installation_changed = True

    def _apply_session_state(self, state: str, *, is_start: bool) -> None:
        """Hide for a present state; otherwise show once (re-executing first if the installation changed)."""
        if state in SESSION_PRESENT_STATES:
            self._hide()
            return
        if self._is_shown:
            self._draw()
            return
        if self._is_installation_changed:
            self._is_installation_changed = False
            self._re_execute()
        self._show_and_draw(waits_for_tray=is_start)

    def _re_execute(self) -> None:
        """Replace the process with a fresh one; the call returns only if that failed, which is logged."""
        self._close_no_tray_notice()
        self._deps.re_execute()
        LOGGER.warning("could not re-execute the resident after the installation changed; it carries on")

    def _show_and_draw(self, *, waits_for_tray: bool) -> None:
        """Draw the icon, then show it; with ``waits_for_tray``, start the 20 s wait when no host shows it.

        The draw comes first: on an icon that is not on the bus it only stores the look, so the first export already
        carries it. Shown first, the icon would go out with the tray icon's starting look, the red recording one.
        """
        self._draw()
        self._is_shown = True
        self._is_host_showing = self._tray.show()
        if waits_for_tray and not self._is_host_showing:
            self._wait_generation += 1
            generation = self._wait_generation
            self._deps.call_later(TRAY_HOST_WAIT_S, lambda: self._on_tray_wait_over(generation))

    def _hide(self) -> None:
        """Take the icon off the bus (if shown) and make every pending timer stale."""
        self._wait_generation += 1
        self._close_no_tray_notice()
        if self._is_shown:
            self._tray.hide()
        self._is_shown = False
        self._is_host_showing = False

    def _is_wait_stale(self, generation: int) -> bool:
        """Return whether a timer set at ``generation`` must do nothing: hidden, hosted or superseded since."""
        return generation != self._wait_generation or not self._is_shown or self._is_host_showing

    def _on_tray_wait_over(self, generation: int) -> None:
        """Say that no tray showed up; with buttons offer a start and wait, without them quit."""
        if self._is_wait_stale(generation):
            return
        notifier = self._deps.notifier
        if not notifier.can_show_buttons():
            notifier.show(NO_TRAY_NOTICE_KEY, NO_TRAY_SUMMARY, NO_TRAY_BODY)
            self._deps.quit(0)
            return
        self._is_notice_open = True
        notifier.show(
            NO_TRAY_NOTICE_KEY,
            NO_TRAY_SUMMARY,
            NO_TRAY_BODY,
            actions=[(START_RECORDING_ACTION_ID, START_RECORDING_BUTTON_LABEL)],
            on_action=self._on_no_tray_button,
        )
        self._deps.call_later(NO_TRAY_BUTTON_WAIT_S, lambda: self._on_button_wait_over(generation))

    def _on_no_tray_button(self, _action_id: str) -> None:
        """Start a recording in the configured mode, then quit; a button left on a closed notice does nothing."""
        if not self._is_notice_open:
            return
        modes = self._start_modes(self._settings_or_defaults())
        self._deps.start_recording(modes[0])
        self._deps.quit(0)

    def _on_button_wait_over(self, generation: int) -> None:
        """Quit when nobody pressed the button and no tray came in the two minutes."""
        if self._is_wait_stale(generation):
            return
        self._deps.quit(0)

    def _close_no_tray_notice(self) -> None:
        """Close the no-tray notice if it is open."""
        if self._is_notice_open:
            self._is_notice_open = False
            self._deps.notifier.close(NO_TRAY_NOTICE_KEY)

    def _start_from_menu(self, item_id: int) -> None:
        """Start a recording in the first (configured) or second start mode; a missing second mode does nothing."""
        modes = self._start_modes(self._settings_or_defaults())
        mode_position = 0 if item_id == START_CONFIGURED_ITEM_ID else 1
        if mode_position < len(modes):
            self._deps.start_recording(modes[mode_position])

    def _draw(self) -> None:
        """Draw the current look and menu; one read of the transcriptions serves both."""
        look = self._current_look()
        self._tray.set_state(look.icon_name, look.tooltip, self._build_menu(look))

    def _build_menu(self, look: _Look) -> list[MenuItem]:
        """Return the idle menu under ``look``'s status line, and keep what its "Recent recordings" items open."""
        settings = self._settings_or_defaults()
        modes = self._start_modes(settings)
        recent_recordings = self._recent_recordings_item(settings.recordings_dir)
        return idle_menu(
            look.status_line,
            modes,
            has_last_recording=self._last_recording_folder() is not None,
            recent_recordings=recent_recordings,
        )

    def _recent_recordings_item(self, recordings_dir: Path) -> MenuItem | None:
        """Return the "Recent recordings" submenu, or None when there is no meeting or the folder cannot be read.

        A recordings folder that cannot be listed (a file in its place, a dropped network folder) leaves the item out,
        and each distinct error is logged once: this runs on every draw, and must never keep the idle icon hidden.

        Parameters
        ----------
        recordings_dir
            The configured recordings folder.
        """
        try:
            meetings = list_recent_meetings(recordings_dir)
        except OSError as err:
            error_text = f"{type(err).__name__}: {err}"
            if error_text != self._last_recent_recordings_error_text:
                LOGGER.warning("cannot list the recent recordings in %s: %s", recordings_dir, error_text)
                self._last_recent_recordings_error_text = error_text
            self._recent_targets = {}
            return None
        self._last_recent_recordings_error_text = ""
        recent_recordings, self._recent_targets = recent_recordings_item(meetings, self._meeting_item_ids, date.today())
        return recent_recordings

    def _current_look(self) -> _Look:
        """Return the status line, icon and tooltip for the transcriptions in progress."""
        progress = _pick_progress(self._deps.read_transcriptions())
        if progress is None:
            return _Look(IDLE_STATUS_LINE, ICON_IDLE, IDLE_TOOLTIP)
        status_line, tooltip = _describe_progress(progress)
        return _Look(status_line, ICON_WORKING, tooltip)

    def _settings_or_defaults(self) -> Settings:
        """Return the config's settings, or the defaults (logging each distinct error once) when it is invalid."""
        try:
            settings = self._deps.load_settings()
        except ConfigError as err:
            error_text = str(err)
            if error_text != self._last_config_error_text:
                LOGGER.warning("the config is invalid; the menu uses the defaults: %s", error_text)
                self._last_config_error_text = error_text
            return Settings()
        self._last_config_error_text = ""
        return settings

    def _start_modes(self, settings: Settings) -> tuple[str, ...]:
        """Return the modes a start is offered for under ``settings``."""
        return available_start_modes(settings.default_mode, self._is_obs_set_up(settings))

    def _is_obs_set_up(self, settings: Settings) -> bool:
        """Return whether OBS is set up for duotape; a check that raises means not (each distinct error logged once).

        Parameters
        ----------
        settings
            The settings that name OBS's profile and collection.
        """
        try:
            is_set_up = self._deps.is_obs_set_up(settings)
        except OBS_CHECK_ERRORS as err:
            error_text = f"{type(err).__name__}: {err}"
            if error_text != self._last_obs_check_error_text:
                LOGGER.warning("cannot tell whether OBS is set up; offering audio only: %s", error_text)
                self._last_obs_check_error_text = error_text
            return False
        self._last_obs_check_error_text = ""
        return is_set_up

    def _last_recording_folder(self) -> Path | None:
        """Return the folder ``status.json`` names, when it still exists and can be looked at."""
        status = self._deps.read_status()
        if status is None or not status.folder:
            return None
        folder = Path(status.folder)
        # os.path rather than Path: on Python 3.11 to 3.13, Path.is_dir raises for any error but not-found (a parent
        # that cannot be searched, a network folder whose connection dropped), and this runs on every draw, so a
        # raise here would keep the idle icon hidden.
        return folder if os.path.isdir(folder) else None
