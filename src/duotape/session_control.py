"""The recording session's control over D-Bus: ``duotape discard`` asks the running supervisor to discard its recording.

The supervisor serves one method, ``Discard(s invocation_id) -> (s answer)``, on a well-known name of its own, so that
the command line talks to the supervisor and no one else. Its answers are the ones ``discard.py`` names. PyGObject is
imported only through ``session_bus.load_gio``, so this module imports without it.

Serving is a convenience of the command line, never a requirement of a recording: a service that cannot be set up is
logged and left out, and the recording starts all the same.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from duotape.session_bus import connect, load_gio

LOGGER = logging.getLogger(__name__)

SESSION_CONTROL_BUS_NAME = "io.github.zvibaratz.duotape.Session"
SESSION_CONTROL_OBJECT_PATH = "/io/github/zvibaratz/duotape/Session"
SESSION_CONTROL_INTERFACE = "io.github.zvibaratz.duotape.Session"
DISCARD_METHOD = "Discard"
INTROSPECTION_XML = (
    f'<node><interface name="{SESSION_CONTROL_INTERFACE}">'
    f'<method name="{DISCARD_METHOD}">'
    '<arg type="s" name="invocation_id" direction="in"/><arg type="s" name="answer" direction="out"/>'
    "</method></interface></node>"
)
# Long enough for a supervisor that is busy in a step of its own; the supervisor serves its events during its waits.
DISCARD_CALL_TIMEOUT_MS = 15_000
HANDLER_FAILED_ERROR = "io.github.zvibaratz.duotape.Error.Failed"
HANDLER_FAILED_MESSAGE = "the supervisor could not handle the request"
PYGOBJECT_MISSING_PROBLEM = "PyGObject is missing"


class SessionControlError(RuntimeError):
    """Raised when the supervisor's control cannot be reached or does not answer.

    Attributes
    ----------
    is_supervisor_missing
        True when nothing serves the control (no supervisor, or no PyGObject or bus to ask it with): the request was
        not delivered. False for a call that timed out or got no reply: it may have been delivered.
    """

    def __init__(self, message: str, *, is_supervisor_missing: bool = True) -> None:
        super().__init__(message)
        self.is_supervisor_missing = is_supervisor_missing


class SessionControl:
    """The served control; ``close`` stops serving, and does nothing when nothing is served."""

    def __init__(
        self, connection: Any = None, registration_id: int = 0, name_owner_id: int = 0, gio: Any = None
    ) -> None:
        self._connection = connection
        self._registration_id = registration_id
        self._name_owner_id = name_owner_id
        self._gio = gio

    def close(self) -> None:
        """Stop serving: release the bus name and unregister the object. Harmless when nothing is served, or twice."""
        if self._connection is not None and self._registration_id:
            self._connection.unregister_object(self._registration_id)
        if self._gio is not None and self._name_owner_id:
            self._gio.bus_unown_name(self._name_owner_id)
        self._registration_id = 0
        self._name_owner_id = 0


def serve_session_control(on_discard: Callable[[str], str], *, bus_address: str | None = None) -> SessionControl:
    """Serve ``Discard`` on the bus, answering each call with ``on_discard``'s answer; never raise.

    Calls are answered from the default GLib main context, which the supervisor's main loop and waits serve. A control
    that cannot be served (no PyGObject, no bus, the object or the name taken) is logged, and a control whose
    ``close`` does nothing is returned: ``duotape discard`` then finds no supervisor, and the recording is unaffected.

    Parameters
    ----------
    on_discard
        Called with the invocation ID a caller asked about; returns the answer to send back.
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.

    Returns
    -------
    SessionControl
        What stops the serving.
    """
    modules = load_gio()
    if modules is None:
        LOGGER.warning("duotape discard is unavailable: PyGObject is missing")
        return SessionControl()
    gio, glib = modules

    def on_method_call(
        _connection: Any, _sender: str, _path: str, _interface: str, _method: str, parameters: Any, invocation: Any
    ) -> None:
        (invocation_id,) = parameters.unpack()
        # A handler that raises would leave the caller waiting out its timeout; tell it, and keep the supervisor.
        try:
            answer = on_discard(invocation_id)
        except Exception:  # noqa: BLE001 - the boundary of a callback that GLib would otherwise swallow silently
            LOGGER.exception("the discard request failed")
            invocation.return_dbus_error(HANDLER_FAILED_ERROR, HANDLER_FAILED_MESSAGE)
            return
        invocation.return_value(glib.Variant("(s)", (answer,)))

    try:
        connection = connect(gio, bus_address)
        interface_info = gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML).interfaces[0]
        registration_id = connection.register_object(
            SESSION_CONTROL_OBJECT_PATH, interface_info, on_method_call, None, None
        )
    except glib.Error as err:
        LOGGER.warning("duotape discard is unavailable: %s", err.message)
        return SessionControl()
    # Not queued: a second supervisor must not wait for the name and take it over later; it is told it lost.
    name_owner_id = gio.bus_own_name_on_connection(
        connection,
        SESSION_CONTROL_BUS_NAME,
        gio.BusNameOwnerFlags.DO_NOT_QUEUE,
        None,
        lambda _connection, _name: LOGGER.warning(
            "duotape discard is unavailable: %s is taken", SESSION_CONTROL_BUS_NAME
        ),
    )
    return SessionControl(connection, registration_id, name_owner_id, gio)


def request_discard(invocation_id: str, *, bus_address: str | None = None) -> str:
    """Ask the running supervisor to discard its recording, if its unit's invocation is ``invocation_id``.

    Parameters
    ----------
    invocation_id
        The session unit's invocation ID, read before the person was asked.
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.

    Returns
    -------
    str
        The supervisor's answer: ``"discarding"``, ``"too-late"`` or ``"not-that-recording"``.

    Raises
    ------
    SessionControlError
        If PyGObject or the bus is missing, no supervisor serves the control (``is_supervisor_missing``), or it does
        not answer in time.
    """
    modules = load_gio()
    if modules is None:
        raise SessionControlError(PYGOBJECT_MISSING_PROBLEM)
    gio, glib = modules
    try:
        connection = connect(gio, bus_address)
        reply = connection.call_sync(
            SESSION_CONTROL_BUS_NAME,
            SESSION_CONTROL_OBJECT_PATH,
            SESSION_CONTROL_INTERFACE,
            DISCARD_METHOD,
            glib.Variant("(s)", (invocation_id,)),
            glib.VariantType("(s)"),
            gio.DBusCallFlags.NONE,
            DISCARD_CALL_TIMEOUT_MS,
            None,
        )
    except glib.Error as err:
        is_nobody_serving = any(
            err.matches(gio.dbus_error_quark(), error_code)
            for error_code in (gio.DBusError.SERVICE_UNKNOWN, gio.DBusError.NAME_HAS_NO_OWNER)
        )
        raise SessionControlError(err.message, is_supervisor_missing=is_nobody_serving) from err
    (answer,) = reply.unpack()
    return answer
