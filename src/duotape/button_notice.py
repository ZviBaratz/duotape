"""A notification re-shown with buttons and served for up to ten minutes.

A short-lived unit shows the "Saved" or "Transcript ready" notification again, in place, with buttons. It then waits in
a GLib main loop: a click opens the file or the folder, and the wait ends when the notification closes, when the open
is done, or after ``BUTTON_WAIT_LIMIT_S``. A finished open keeps the loop alive for ``OPEN_HANDOFF_GRACE_S`` more.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from duotape.file_manager import open_folder
from duotape.file_opener import open_file
from duotape.notifications import (
    ACTIONS_CAPABILITY,
    NOTIFICATION_APP_NAME,
    LibNotify,
    Urgency,
    escape_body_markup,
    load_libnotify,
)
from duotape.session_bus import load_gio

LOGGER = logging.getLogger(__name__)
# How long the process waits for a click when the notification stays open (the global "buttons after the stop" rule).
BUTTON_WAIT_LIMIT_S = 600
# After an open is done the loop runs this long before it quits, so an ``xdg-open`` that the open started in a systemd
# scope has left the unit's cgroup before the unit's main process exits (the unit's stop would kill it otherwise).
OPEN_HANDOFF_GRACE_S = 5
PLAY_ACTION = "play"
OPEN_FOLDER_ACTION = "open-folder"
OPEN_TRANSCRIPT_ACTION = "open-transcript"
PLAY_LABEL = "Play"
OPEN_FOLDER_LABEL = "Open folder"
OPEN_TRANSCRIPT_LABEL = "Open transcript"
NO_ACTIVATION_TOKEN = ""
CLOSED_SIGNAL = "closed"


@dataclass(frozen=True)
class ButtonNotice:
    """The text of a notification to show with buttons.

    Parameters
    ----------
    summary
        The title.
    body
        The raw body, as given to ``Notifier.show``; ``serve_buttons`` escapes it once, when it shows it.
    icon
        An icon name.
    urgency
        Critical notifications never expire on their own.
    replaces_id
        The server's id of the notification to replace in place, or 0 for a new one.
    """

    summary: str
    body: str
    icon: str
    urgency: Urgency
    replaces_id: int = 0


@dataclass(frozen=True)
class NoticeButton:
    """One button.

    Parameters
    ----------
    action_id
        The id libnotify reports on a click.
    label
        The button's text.
    target
        The file or folder the click opens.
    opens_folder
        Whether ``target`` is a folder (shown in the file manager) rather than a file (opened with its application).
    """

    action_id: str
    label: str
    target: Path
    opens_folder: bool


def saved_buttons(folder: Path, listening_copy: Path | None) -> list[NoticeButton]:
    """Return the buttons of "Saved": Play when there is a listening copy, then Open folder."""
    buttons = []
    if listening_copy is not None:
        buttons.append(NoticeButton(PLAY_ACTION, PLAY_LABEL, listening_copy, opens_folder=False))
    buttons.append(NoticeButton(OPEN_FOLDER_ACTION, OPEN_FOLDER_LABEL, folder, opens_folder=True))
    return buttons


def transcript_buttons(transcript: Path) -> list[NoticeButton]:
    """Return the buttons of "Transcript ready": Open transcript, then Open folder on its parent."""
    return [
        NoticeButton(OPEN_TRANSCRIPT_ACTION, OPEN_TRANSCRIPT_LABEL, transcript, opens_folder=False),
        NoticeButton(OPEN_FOLDER_ACTION, OPEN_FOLDER_LABEL, transcript.parent, opens_folder=True),
    ]


class ButtonWait:
    """What the main loop is waiting for. Each event is one method.

    The wait is over when:

    - the notification is closed and no open is pending: ``finish`` is called at once;
    - the time limit passes, pending open or not: ``finish`` is called at once;
    - an open that a click started reports it is done: ``finish_after_grace`` is called, and it calls ``finish`` after
      ``OPEN_HANDOFF_GRACE_S``. A close or the time limit during that grace changes nothing.

    Only the first click counts. An event after the wait is over changes nothing.
    """

    def __init__(self, finish: Callable[[], None], finish_after_grace: Callable[[], None]) -> None:
        self._finish = finish
        self._finish_after_grace = finish_after_grace
        self._was_clicked = False
        self._is_open_pending = False
        self._is_closed = False
        self._is_done = False
        self.has_timed_out = False

    def accept_click(self) -> bool:
        """Return whether this click should start an open: only the first does, and not after the wait is over."""
        if self._was_clicked or self._is_done:
            return False
        self._was_clicked = True
        self._is_open_pending = True
        return True

    def open_is_done(self) -> None:
        """Start ending the wait, after the grace: the open that a click started is done, worked or not."""
        self._is_open_pending = False
        if self._is_done:
            return
        self._is_done = True
        self._finish_after_grace()

    def notification_closed(self) -> None:
        """Record the close, and end the wait unless an open is still pending."""
        self._is_closed = True
        if not self._is_open_pending:
            self._end()

    def time_limit_passed(self) -> None:
        """End the wait because the time limit passed, pending open or not."""
        self.has_timed_out = True
        self._end()

    def _end(self) -> None:
        if self._is_done:
            return
        self._is_done = True
        self._finish()


def serve_buttons(
    notice: ButtonNotice,
    buttons: Sequence[NoticeButton],
    *,
    wait_limit_s: int = BUTTON_WAIT_LIMIT_S,
    load_libnotify: Callable[[], LibNotify | None] = load_libnotify,
    load_gio: Callable[[], tuple[Any, Any] | None] = load_gio,
    open_folder: Callable[..., None] = open_folder,
    open_file: Callable[..., None] = open_file,
) -> bool:
    """Show ``notice`` with ``buttons`` and serve clicks in a GLib main loop until the wait is over.

    Parameters
    ----------
    notice
        The text to show; its raw body is escaped here, once.
    buttons
        One action per button.
    wait_limit_s
        The longest the loop runs, in whole seconds.
    load_libnotify, load_gio, open_folder, open_file
        The libraries and openers; tests pass stand-ins.

    Returns
    -------
    bool
        False, with nothing shown, when libnotify or GLib is missing, ``init`` fails, the server lacks the
        ``actions`` capability or ``show()`` fails; True once the loop has ended.
    """
    libnotify = load_libnotify()
    gio_and_glib = load_gio()
    if libnotify is None or gio_and_glib is None:
        LOGGER.info("buttons are not shown: libnotify or GLib is missing")
        return False
    notify, glib_error = libnotify
    _gio, glib = gio_and_glib
    if not notify.init(NOTIFICATION_APP_NAME):
        LOGGER.info("buttons are not shown: libnotify could not start")
        return False
    if ACTIONS_CAPABILITY not in notify.get_server_caps():
        LOGGER.info("buttons are not shown: the notification server has no '%s' capability", ACTIONS_CAPABILITY)
        return False

    main_loop = glib.MainLoop()

    def quit_after_grace() -> None:
        glib.timeout_add_seconds(OPEN_HANDOFF_GRACE_S, handle_grace_passed)

    def handle_grace_passed() -> bool:
        main_loop.quit()
        return False  # GLib removes a source whose callback returns False

    wait = ButtonWait(main_loop.quit, quit_after_grace)

    def handle_time_limit() -> bool:
        wait.time_limit_passed()
        return False  # GLib removes a source whose callback returns False

    def handle_click(notification: Any, action_id: str, _user_data: object) -> None:
        button = next((button for button in buttons if button.action_id == action_id), None)
        if button is None or not wait.accept_click():
            return
        get_token = getattr(notification, "get_activation_token", None)
        activation_token = (get_token() if get_token is not None else NO_ACTIVATION_TOKEN) or NO_ACTIVATION_TOKEN
        opener = open_folder if button.opens_folder else open_file
        opener(button.target, activation_token=activation_token, on_done=wait.open_is_done)

    notification = build_notification(notify, notice, buttons, handle_click)
    notification.connect(CLOSED_SIGNAL, lambda _notification: wait.notification_closed())
    try:
        notification.show()
    except glib_error as err:
        LOGGER.warning("could not show notification '%s' with buttons: %s", notice.summary, err)
        return False

    timeout_source_id = glib.timeout_add_seconds(wait_limit_s, handle_time_limit)
    main_loop.run()
    # Remove the source only when it did not fire: a fired source is already gone, and removing it again warns.
    if not wait.has_timed_out:
        glib.source_remove(timeout_source_id)
    return True


def build_notification(
    notify: Any,
    notice: ButtonNotice,
    buttons: Sequence[NoticeButton],
    on_click: Callable[[Any, str, object], None],
) -> Any:
    """Return a libnotify notification for ``notice``, with one action per button; the body is escaped here."""
    notification = notify.Notification(
        id=notice.replaces_id,
        summary=notice.summary,
        body=escape_body_markup(notice.body),
        icon_name=notice.icon,
    )
    notification.set_urgency(notify.Urgency(int(notice.urgency)))
    is_critical = notice.urgency == Urgency.CRITICAL
    notification.set_timeout(notify.EXPIRES_NEVER if is_critical else notify.EXPIRES_DEFAULT)
    for button in buttons:
        notification.add_action(button.action_id, button.label, on_click, None)
    return notification
