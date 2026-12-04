"""Open a file through the desktop portal, handing it over as an open descriptor, not a path.

``org.freedesktop.portal.Desktop``'s ``OpenURI.OpenFile`` takes a file descriptor, so no process gets the meeting
file's path in its arguments, and the application that opens it is started by the desktop, outside the recording's own
unit. Without a portal, ``file_manager.open_in_scope`` runs ``xdg-open`` with the path.

``OpenFile`` replies at once with a ``Request`` handle; the outcome is that Request's ``Response`` signal, sent after
the portal has decided how to open the file (possibly after the user chose an application). The portal closes the
requests of a caller that left the bus, so a caller that must outlive the open waits for the Response.
"""

from __future__ import annotations

import logging
import os
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from duotape.file_manager import ignore_completion, open_in_scope, run_fallback_then_done
from duotape.session_bus import connect, load_gio

LOGGER = logging.getLogger(__name__)

PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
OPEN_URI_INTERFACE = "org.freedesktop.portal.OpenURI"
OPEN_FILE_METHOD = "OpenFile"
# Long enough for the bus to start the portal, as it does on the first call after login.
OPEN_FILE_TIMEOUT_MS = 15_000
# The portal's "parent window" argument: none, so the portal does not tie the application's window to one of ours.
NO_PARENT_WINDOW = ""
# Where in the message's descriptor list the one file sits.
FILE_DESCRIPTOR_INDEX = 0
ACTIVATION_TOKEN_OPTION = "activation_token"
HANDLE_TOKEN_OPTION = "handle_token"
HANDLE_TOKEN_PREFIX = "duotape_"
HANDLE_TOKEN_RANDOM_BYTES = 8
REQUEST_INTERFACE = "org.freedesktop.portal.Request"
RESPONSE_SIGNAL = "Response"
# The portal's Request objects live under this path, then the caller's unique name, then the handle token.
REQUEST_PATH_PREFIX = "/org/freedesktop/portal/desktop/request"
# The Response's code (the first argument): 0 the user opened it, 1 the user cancelled, 2 anything else went wrong.
RESPONSE_FAILED_CODE = 2


def new_handle_token() -> str:
    """Return a random token for the Request's object path."""
    return HANDLE_TOKEN_PREFIX + secrets.token_hex(HANDLE_TOKEN_RANDOM_BYTES)


def expected_request_path(unique_name: str, handle_token: str) -> str:
    """Return the path of the Request that a call from ``unique_name`` with ``handle_token`` gets.

    The portal turns the caller's unique name, ``:1.42``, into ``1_42``.
    """
    sender_part = unique_name.removeprefix(":").replace(".", "_")
    return f"{REQUEST_PATH_PREFIX}/{sender_part}/{handle_token}"


def build_open_file_parameters(glib: Any, activation_token: str | None, handle_token: str) -> Any:
    """Return ``OpenFile``'s parameters; the options hold the handle token and, when given, the activation token."""
    options = {HANDLE_TOKEN_OPTION: glib.Variant("s", handle_token)}
    if activation_token:
        options[ACTIVATION_TOKEN_OPTION] = glib.Variant("s", activation_token)
    return glib.Variant("(sha{sv})", (NO_PARENT_WINDOW, FILE_DESCRIPTOR_INDEX, options))


def open_file(
    file: Path,
    *,
    bus_address: str | None = None,
    open_in_scope: Callable[[Path], None] = open_in_scope,
    activation_token: str | None = "",
    on_done: Callable[[], None] = ignore_completion,
) -> None:
    """Ask the desktop portal to open ``file`` with its default application; fall back to ``open_in_scope``.

    The call does not block: its answer arrives in the default main context, which the supervisor's main loop serves.
    A file that cannot be opened, or that is a link, is logged, and nothing else runs (``on_done`` still does). The
    portal's own failure (``Response`` code 2) is logged and does not run the fallback: the portal already tried, and
    ``xdg-open`` would show the same failure. A ``Response`` that never comes is bounded by the caller
    (``ButtonWait``'s time limit).

    Parameters
    ----------
    file
        The file to open.
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.
    open_in_scope
        What opens the file when no portal answers over D-Bus.
    activation_token
        The click's activation token, so the application raises its window; None or empty for none.
    on_done
        Called exactly once: on the portal's ``Response`` (whatever its code), after the fallback ran, or after the
        file could not be opened.
    """
    try:
        # O_NOFOLLOW: a link, such as one planted in a meeting folder, is refused like a missing file.
        file_descriptor = os.open(file, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError as err:
        LOGGER.warning("cannot open %s: %s", file, err)
        on_done()
        return
    modules = load_gio()
    if modules is None:
        os.close(file_descriptor)
        run_fallback_then_done(file, open_in_scope, on_done)
        return
    gio, glib = modules
    try:
        connection = connect(gio, bus_address)
    except glib.Error as err:
        LOGGER.warning("cannot reach the session bus to open %s: %s", file, err.message)
        os.close(file_descriptor)
        run_fallback_then_done(file, open_in_scope, on_done)
        return

    handle_token = new_handle_token()
    expected_path = expected_request_path(connection.get_unique_name(), handle_token)
    subscription_ids: list[int] = []
    is_finished = False

    def unsubscribe_from_responses() -> None:
        for subscription_id in subscription_ids:
            connection.signal_unsubscribe(subscription_id)
        subscription_ids.clear()

    def finish() -> None:
        """Unsubscribe from every Response and call ``on_done``, once however many paths reach it."""
        nonlocal is_finished
        if is_finished:
            return
        is_finished = True
        unsubscribe_from_responses()
        on_done()

    def on_response(
        _connection: Any, _sender: str, _path: str, _interface: str, _signal: str, parameters: Any, *_: Any
    ) -> None:
        response_code = parameters.unpack()[0]
        if response_code == RESPONSE_FAILED_CODE:
            LOGGER.warning("the portal failed to open %s", file)
        finish()

    def subscribe_to_response(request_path: str) -> None:
        subscription_id = connection.signal_subscribe(
            PORTAL_BUS_NAME, REQUEST_INTERFACE, RESPONSE_SIGNAL, request_path, None,
            gio.DBusSignalFlags.NONE, on_response, None,
        )  # fmt: skip
        subscription_ids.append(subscription_id)

    def on_reply(source: Any, result: Any) -> None:
        try:
            reply, _returned_descriptors = source.call_with_unix_fd_list_finish(result)
        except glib.Error as err:
            LOGGER.info("no portal answered over D-Bus (%s); using xdg-open", err.message)
            unsubscribe_from_responses()
            run_fallback_then_done(file, open_in_scope, finish)
            return
        (returned_path,) = reply.unpack()
        # An older portal ignores the token and picks its own path: follow that one too.
        if returned_path != expected_path and not is_finished:
            subscribe_to_response(returned_path)

    try:
        parameters = build_open_file_parameters(glib, activation_token, handle_token)
    except BaseException:
        # Nothing owns the descriptor yet; close it, and let the failure go on.
        os.close(file_descriptor)
        raise
    # Subscribe before the call: the Response can come before the reply is handled.
    subscribe_to_response(expected_path)
    # The list takes over the descriptor and closes it once the message is sent; nothing here closes it again.
    descriptor_list = gio.UnixFDList.new_from_array([file_descriptor])
    connection.call_with_unix_fd_list(
        PORTAL_BUS_NAME, PORTAL_OBJECT_PATH, OPEN_URI_INTERFACE, OPEN_FILE_METHOD,
        parameters, None, gio.DBusCallFlags.NONE, OPEN_FILE_TIMEOUT_MS, descriptor_list, None, on_reply,
    )  # fmt: skip
