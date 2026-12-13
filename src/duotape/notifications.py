"""Desktop notifications.

The supervisor shows its notifications through libnotify, so they can be replaced and carry buttons; without
libnotify's typelib it falls back to ``notify-send``. The CLI, the transcription job and the crash alert each show one
and exit: through ``notify-send``, or through libnotify when ``notify-send`` is not installed. The launch notice
(``notify_replacing``) goes through libnotify first, so that it can replace the last one.
"""

from __future__ import annotations

import html
import logging
import subprocess
import sys
from collections.abc import Callable, Sequence
from enum import IntEnum
from pathlib import Path
from typing import Any, Protocol

from duotape.fs_utils import atomic_write_text
from duotape.package_data import ICON_APP, ICON_RECORDING, ICON_RECORDING_WARNING, ICON_WARNING

LOGGER = logging.getLogger(__name__)
# The name notifications are sent under. It must not be the launcher's desktop file ID ("duotape", for
# duotape.desktop): GNOME ties such notifications to the launcher's app and deletes them all the moment the process
# that sent them exits, so "Saved", "Transcript ready" and the crash alert would vanish unread. A name with a space can
# never be a desktop file ID.
NOTIFICATION_APP_NAME = "duotape recorder"
NOTIFY_SEND_TIMEOUT_S = 5
NOTIFY_SEND_URGENCY_NAMES = ("low", "normal", "critical")
# What the Notifier's notify-send fallback sends in place of the red icons. notify-send can neither close nor replace a
# notification, so a red one would stay on screen after the recording stops; like the one-offs, it is never red.
NOTIFY_SEND_ICON_FOR_RED_ICON = {
    ICON_RECORDING: ICON_APP,
    ICON_RECORDING_WARNING: ICON_WARNING,
}
# libnotify's notification id is a gint; a stored number above it cannot be an id the server gave.
MAX_NOTIFICATION_ID = 2**31 - 1
LIBNOTIFY_NAMESPACE = "Notify"
LIBNOTIFY_VERSION = "0.7"
# The notification server's capability for buttons (``Notify.get_server_caps()`` lists it).
ACTIONS_CAPABILITY = "actions"
# libnotify's module and GLib's error class (gi raises GLib.Error from C calls).
LibNotify = tuple[Any, type[Exception]]


class Urgency(IntEnum):
    """Notification urgency; critical notifications stay until dismissed."""

    LOW = 0
    NORMAL = 1
    CRITICAL = 2


def load_libnotify() -> LibNotify | None:
    """Return libnotify's module and GLib's error class, or None without PyGObject or libnotify's typelib."""
    try:
        import gi

        gi.require_version(LIBNOTIFY_NAMESPACE, LIBNOTIFY_VERSION)
        from gi.repository import GLib, Notify
    except (ImportError, ValueError) as err:
        # No PyGObject, or no libnotify typelib (gir1.2-notify-0.7 on Debian and Ubuntu).
        LOGGER.info("libnotify is not available: %s", err)
        return None
    return Notify, GLib.Error


def escape_body_markup(body: str) -> str:
    """Return the body with ``&``, ``<`` and ``>`` escaped, so a markup-rendering server shows it as written.

    Device names and folder paths reach the body, and a device sets its own name. The body is always escaped, never
    after asking the server: a failed query reads as "no markup", and the daemon can change during a session. The
    cost is a literal ``&amp;`` on a rare server that shows bodies as plain text.
    """
    return html.escape(body, quote=False)


def is_libnotify_available() -> bool:
    """Return whether notifications can go through libnotify, with buttons."""
    return load_libnotify() is not None


class Notifier:
    """Shows notifications that replace each other by key and can carry buttons.

    Button callbacks run in the GLib main loop, so the supervisor's loop must be running.

    Parameters
    ----------
    app_name
        The application name shown with each notification.
    notify_module, glib_error
        libnotify's module and its error class; loaded from PyGObject unless given (tests pass stand-ins).
    """

    def __init__(
        self,
        app_name: str = NOTIFICATION_APP_NAME,
        *,
        notify_module: Any = None,
        glib_error: type[Exception] | None = None,
    ) -> None:
        self._notifications_by_key: dict[str, Any] = {}
        # gi raises GLib.Error from C calls; keep the class to catch exactly that.
        self._glib_error: type[Exception] = glib_error or RuntimeError
        if notify_module is None:
            libnotify = load_libnotify()
            if libnotify is None:
                # A recorder that cannot say "Recording" must still record and still say so, so it falls back to
                # notify-send.
                LOGGER.warning("libnotify is not available; using notify-send, without buttons")
                self._notify = None
                return
            notify_module, self._glib_error = libnotify
        # libnotify's module once it initialized; None means notifications go through notify-send, without buttons.
        self._notify = notify_module if notify_module.init(app_name) else None

    def show(
        self,
        key: str,
        summary: str,
        body: str,
        *,
        urgency: Urgency = Urgency.NORMAL,
        icon: str = ICON_APP,
        actions: Sequence[tuple[str, str]] = (),
        on_action: Callable[[str], None] | None = None,
    ) -> None:
        """Show a notification, replacing the previous one with the same key.

        Parameters
        ----------
        key
            Notifications with the same key replace each other (e.g. "recording", "warning:mic-silent").
        summary, body
            The text.
        urgency
            Critical notifications never expire on their own.
        icon
            An icon name or path.
        actions
            Buttons as ``(action id, label)`` pairs.
        on_action
            Called with the action id when a button is clicked.
        """
        if self._notify is None:
            send_with_notify_send(summary, body, urgency, NOTIFY_SEND_ICON_FOR_RED_ICON.get(icon, icon))
            return
        body = escape_body_markup(body)
        notification = self._notifications_by_key.get(key)
        if notification is None:
            notification = self._notify.Notification.new(summary, body, icon)
            self._notifications_by_key[key] = notification
        else:
            notification.update(summary, body, icon)
            notification.clear_actions()
        notification.set_urgency(self._notify.Urgency(int(urgency)))
        # Reused notifications keep their last timeout, so set it every time: a "Recording" that never expired must
        # not turn into a "Saved" that never expires.
        is_critical = urgency == Urgency.CRITICAL
        notification.set_timeout(self._notify.EXPIRES_NEVER if is_critical else self._notify.EXPIRES_DEFAULT)
        for action_id, label in actions:
            notification.add_action(action_id, label, self._make_action_callback(on_action), None)
        try:
            notification.show()
        except self._glib_error as err:
            LOGGER.warning("could not show notification '%s': %s", summary, err)

    def can_show_buttons(self) -> bool:
        """Return whether the notification server shows buttons.

        False when libnotify is not loaded or the capability query fails: without buttons there is no way to answer
        a question in a notification.
        """
        if self._notify is None:
            return False
        try:
            server_capabilities = self._notify.get_server_caps()
        except self._glib_error as err:
            LOGGER.warning("could not ask the notification server for its capabilities: %s", err)
            return False
        return ACTIONS_CAPABILITY in (server_capabilities or [])

    def notification_id(self, key: str) -> int:
        """Return the server's id of the notification shown under ``key``, or 0 when there is none.

        A notification sent through ``notify-send`` is never kept, so its key has no id. A later notification can
        replace the shown one by passing this id.
        """
        notification = self._notifications_by_key.get(key)
        if notification is None:
            return 0
        return int(notification.props.id)

    def close(self, key: str) -> None:
        """Close a notification if it is showing."""
        notification = self._notifications_by_key.pop(key, None)
        if notification is None:
            return
        try:
            notification.close()
        except self._glib_error as err:
            LOGGER.debug("could not close notification %s: %s", key, err)

    @staticmethod
    def _make_action_callback(on_action: Callable[[str], None] | None) -> Callable[[object, str, object], None]:
        def handle_action(_notification: object, action_id: str, _user_data: object) -> None:
            if on_action is not None:
                on_action(action_id)

        return handle_action


class OneOffNotifier(Protocol):
    """What shows a one-off notification (``notify_once``); tests pass a stand-in."""

    def __call__(self, summary: str, body: str, urgency: Urgency = ..., *, icon: str = ...) -> None:
        """Show a notification that nothing replaces or closes later."""


def notify_once(
    summary: str,
    body: str,
    urgency: Urgency = Urgency.NORMAL,
    *,
    icon: str = ICON_APP,
    load_libnotify: Callable[[], LibNotify | None] = load_libnotify,
) -> None:
    """Show a one-off notification with ``notify-send``, or through libnotify when ``notify-send`` is not installed.

    ``notify-send`` comes first because it is cut off after ``NOTIFY_SEND_TIMEOUT_S``, where libnotify would wait 25 s
    for a server that hangs. A notify-send that runs but fails is not retried through libnotify, which would ask the
    same server. Failures go to stderr; nothing is raised.

    Parameters
    ----------
    summary, body
        The text.
    urgency
        Critical notifications never expire on their own.
    icon
        An icon name: the state the notification reports.
    load_libnotify
        Loads libnotify; tests pass a stand-in.
    """
    failure = _run_notify_send(summary, body, urgency, icon)
    if failure is None:
        return
    if isinstance(failure, FileNotFoundError):
        libnotify = load_libnotify()
        if libnotify is not None and _show_with_libnotify(libnotify, summary, body, urgency, icon):
            return
    _report_on_stderr(summary, body, failure)


def read_stored_notification_id(id_file: Path) -> int | None:
    """Return the notification id kept in ``id_file``.

    None when the file is absent or empty, or holds anything but a whole number from 1 to ``MAX_NOTIFICATION_ID``.
    """
    try:
        stored_text = id_file.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not stored_text.isdecimal():
        return None
    stored_id = int(stored_text)
    return stored_id if 0 < stored_id <= MAX_NOTIFICATION_ID else None


def notify_replacing(
    id_file: Path,
    summary: str,
    body: str,
    *,
    icon: str = ICON_APP,
    load_libnotify: Callable[[], LibNotify | None] = load_libnotify,
) -> None:
    """Show a notification that replaces the one the previous call showed, whose server id is kept in ``id_file``.

    Each launch of ``duotape tray`` calls this, so repeated launches replace the notice instead of stacking. Through
    libnotify the notification takes the stored id and the id the server returns is stored (owner-only). Without
    libnotify it is ``notify_once``, and nothing is stored. libnotify can wait up to 25 s for a server that hangs;
    that is accepted for a launch notice. Failures go to stderr or the log; nothing is raised.

    Parameters
    ----------
    id_file
        Holds the server's id of the last notice; an absent, empty or unparsable file means there is none.
    summary, body
        The text.
    icon
        An icon name or path.
    load_libnotify
        Loads libnotify; tests pass a stand-in.
    """
    libnotify = load_libnotify()
    if libnotify is None or not libnotify[0].init(NOTIFICATION_APP_NAME):
        notify_once(summary, body, icon=icon, load_libnotify=lambda: None)
        return
    notify_module, glib_error = libnotify
    notification = notify_module.Notification.new(summary, escape_body_markup(body), icon)
    previous_id = read_stored_notification_id(id_file)
    if previous_id is not None:
        notification.set_property("id", previous_id)
    try:
        notification.show()
    except glib_error as err:
        LOGGER.warning("libnotify could not show '%s': %s", summary, err)
        _report_on_stderr(summary, body, err)
        return
    try:
        atomic_write_text(id_file, str(int(notification.props.id)))
    except OSError as err:
        LOGGER.warning("could not keep the id of the notice '%s' in %s: %s", summary, id_file, err)


def _show_with_libnotify(libnotify: LibNotify, summary: str, body: str, urgency: Urgency, icon: str) -> bool:
    """Show a notification through libnotify; return False when libnotify cannot show it.

    Parameters
    ----------
    libnotify
        libnotify's module and its error class, as ``load_libnotify`` returns them.
    summary, body
        The text.
    urgency
        Critical notifications never expire on their own.
    icon
        An icon name or path.

    Returns
    -------
    bool
        Whether libnotify showed the notification.
    """
    notify_module, glib_error = libnotify
    if not notify_module.init(NOTIFICATION_APP_NAME):
        return False
    notification = notify_module.Notification.new(summary, escape_body_markup(body), icon)
    notification.set_urgency(notify_module.Urgency(int(urgency)))
    if urgency == Urgency.CRITICAL:
        notification.set_timeout(notify_module.EXPIRES_NEVER)
    try:
        notification.show()
    except glib_error as err:
        LOGGER.warning("libnotify could not show '%s': %s", summary, err)
        return False
    return True


NotifySendFailure = FileNotFoundError | subprocess.CalledProcessError | subprocess.TimeoutExpired


def send_with_notify_send(summary: str, body: str, urgency: Urgency = Urgency.NORMAL, icon: str = ICON_APP) -> None:
    """Show a notification with ``notify-send``; failures go to stderr, never raise.

    Parameters
    ----------
    summary, body
        The text.
    urgency
        Critical notifications never expire on their own.
    icon
        An icon name or path, sent as it is: a caller whose notification cannot be closed must not pass a red icon.
    """
    failure = _run_notify_send(summary, body, urgency, icon)
    if failure is not None:
        _report_on_stderr(summary, body, failure)


def _report_on_stderr(summary: str, body: str, failure: Exception) -> None:
    """Print a notification that could not be shown, with the reason."""
    print(f"duotape: {summary}: {body} (notification failed: {failure})", file=sys.stderr)


def _run_notify_send(summary: str, body: str, urgency: Urgency, icon: str) -> NotifySendFailure | None:
    """Run ``notify-send``; return why it failed, or None when it showed the notification.

    Parameters
    ----------
    summary, body
        The text.
    urgency
        Selects ``notify-send``'s ``--urgency`` name.
    icon
        An icon name or path, for ``--icon``.

    Returns
    -------
    NotifySendFailure | None
        The error that stopped it, or None on success.
    """
    urgency_name = NOTIFY_SEND_URGENCY_NAMES[int(urgency)]
    command = [
        "notify-send",
        f"--app-name={NOTIFICATION_APP_NAME}",
        f"--icon={icon}",
        f"--urgency={urgency_name}",
        # Whatever follows is text, even when it starts with a dash.
        "--",
        summary,
        escape_body_markup(body),
    ]
    try:
        subprocess.run(command, capture_output=True, timeout=NOTIFY_SEND_TIMEOUT_S, check=True)
    except (FileNotFoundError, subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
        return err
    return None
