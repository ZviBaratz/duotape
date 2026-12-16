"""Following the session and transcription units through systemd's user manager on D-Bus.

The tray resident hides while ``duotape-session`` runs and shows again once it is gone; this module is its eyes. It
subscribes to the manager (``Subscribe``), follows ``UnitNew`` and ``UnitRemoved``, and follows the session unit's
``ActiveState`` through ``PropertiesChanged`` on the unit's own object. Every ``SESSION_STATE_RECHECK_S`` seconds it
reads the state again and reports it, changed or not, so a missed signal is healed; the resident's handlers are
idempotent. Calls are synchronous with a short timeout, and none of them raises into the resident. An error that
says there is no unit or no bus means ``inactive``. So does one that says there is no manager, at the first read.
Later, a manager missing from the bus is taken for one that re-executes (``daemon-reexec``, an upgrade of systemd)
and comes back with the session still running, whether ``GetUnit`` or a ``Subscribe`` made again finds it missing.
That error, and any other, such as a timeout, means the state is unknown: nothing is reported and every subscription
stays, until ``UNKNOWN_READS_BEFORE_INACTIVE`` rechecks in a row have not got an answer. A read that gets one, and a
signal that carries the session's state (``PropertiesChanged``, ``UnitRemoved``), start that count again. PyGObject is
imported only through ``session_bus.load_gio``.
"""

from __future__ import annotations

import enum
import logging
from collections.abc import Callable
from typing import Any

from duotape.session_bus import DBUS_PROPERTIES_INTERFACE, connect, load_gio
from duotape.systemd_units import ACTIVATING_STATE, SESSION_UNIT, TRANSCRIBE_UNIT_PREFIX

LOGGER = logging.getLogger(__name__)

SESSION_STATE_RECHECK_S = 30
# What ``start`` returns when systemd did not answer: a state that keeps the resident hidden until the first good read
# or signal, or until ``UNKNOWN_READS_BEFORE_INACTIVE`` rechecks in a row got no answer (then ``inactive``). A resident
# that showed on a read that merely timed out could sit beside the recording's own icon.
STATE_WHEN_UNKNOWN_AT_START = ACTIVATING_STATE
# What an unanswered state does to the resident, which hides while the session runs: after this many rechecks in a row
# that got no answer (a manager away while it re-executes counts as none), the watch gives up waiting and reports
# ``inactive`` (with a warning). An answer between them, from a read or a signal that carries the state, ends the row.
UNKNOWN_READS_BEFORE_INACTIVE = 4
INACTIVE_STATE = "inactive"
UNIT_SUFFIX = ".service"
SESSION_UNIT_NAME = SESSION_UNIT + UNIT_SUFFIX
SYSTEMD_BUS_NAME = "org.freedesktop.systemd1"
MANAGER_OBJECT_PATH = "/org/freedesktop/systemd1"
MANAGER_INTERFACE = "org.freedesktop.systemd1.Manager"
UNIT_INTERFACE = "org.freedesktop.systemd1.Unit"
ACTIVE_STATE_PROPERTY = "ActiveState"
NO_SUCH_UNIT_ERROR = "org.freedesktop.systemd1.NoSuchUnit"
ALREADY_SUBSCRIBED_ERROR = "org.freedesktop.systemd1.AlreadySubscribed"
SERVICE_UNKNOWN_ERROR = "org.freedesktop.DBus.Error.ServiceUnknown"
NAME_HAS_NO_OWNER_ERROR = "org.freedesktop.DBus.Error.NameHasNoOwner"
# What the bus answers for a manager that is not on it; after the first read, a manager re-executing (see above).
MANAGER_MISSING_ERRORS = frozenset({SERVICE_UNKNOWN_ERROR, NAME_HAS_NO_OWNER_ERROR})
# Errors that are systemd's own answers: it is reachable, so they end an outage that ``_log_trouble`` warned about.
ANSWERS_THAT_END_AN_OUTAGE = frozenset({NO_SUCH_UNIT_ERROR, ALREADY_SUBSCRIBED_ERROR})
# An error that says there is no unit (or no manager to have one): the session is not running, except that a manager
# missing after the first read is taken for one re-executing (``MANAGER_MISSING_ERRORS``).
NO_UNIT_ERRORS = frozenset({NO_SUCH_UNIT_ERROR}) | MANAGER_MISSING_ERRORS
# systemd answers in milliseconds; a call that waits longer holds up the resident's main loop, so it gives up.
CALL_TIMEOUT_MS = 3000


class _SubscribeOutcome(enum.Enum):
    """How asking systemd to send signals ended."""

    SUBSCRIBED = enum.auto()
    NO_MANAGER = enum.auto()
    NO_ANSWER = enum.auto()


class _CallFailedError(Exception):
    """A call to systemd failed; ``remote_error`` is the D-Bus error name, empty for a local failure."""

    def __init__(self, remote_error: str, message: str) -> None:
        super().__init__(message)
        self.remote_error = remote_error

    @property
    def is_no_unit(self) -> bool:
        """Whether the error says there is no unit or no manager, as opposed to an answer that did not come."""
        return self.remote_error in NO_UNIT_ERRORS

    @property
    def is_manager_missing(self) -> bool:
        """Whether the error says the manager is not on the bus (for good, or while it re-executes)."""
        return self.remote_error in MANAGER_MISSING_ERRORS


def _is_transcription_unit(unit_name: str) -> bool:
    """Return whether a unit name is one of the transcription jobs (``duotape-transcribe-*.service``)."""
    return unit_name.startswith(TRANSCRIBE_UNIT_PREFIX) and unit_name.endswith(UNIT_SUFFIX)


class UnitWatch:
    """Reports the session unit's state and the coming and going of transcription units.

    A read that fails because there is no unit or no bus reports ``inactive``; so does one that finds no manager on the
    bus at the first read. A read that gets no answer (a timeout, ``NoReply``, any other error), and a later
    ``Subscribe`` or ``GetUnit`` that finds no manager (one re-executing), report nothing and keep every
    subscription; the next recheck reads again. After ``UNKNOWN_READS_BEFORE_INACTIVE`` such rechecks in a
    row, ``inactive`` is reported; a read that gets an answer, or a signal that carries the session's state, starts the
    count again.

    Parameters
    ----------
    on_session_state
        Called with the session unit's ``ActiveState`` at every change, and ``"inactive"`` once the unit is gone or
        once ``UNKNOWN_READS_BEFORE_INACTIVE`` rechecks in a row got no answer; also at each recheck that got one,
        whether or not the state changed.
    on_transcriptions
        Called when a transcription unit appears or disappears, and at each recheck.
    bus_address
        A D-Bus address, as tests give for a private bus; None for the user's session bus.
    recheck_interval_s
        Seconds between rechecks.
    """

    def __init__(
        self,
        on_session_state: Callable[[str], None],
        on_transcriptions: Callable[[], None],
        *,
        bus_address: str | None = None,
        recheck_interval_s: int = SESSION_STATE_RECHECK_S,
    ) -> None:
        self._on_session_state = on_session_state
        self._on_transcriptions = on_transcriptions
        self._bus_address = bus_address
        self._recheck_interval_s = recheck_interval_s
        self._gio: Any = None
        self._glib: Any = None
        self._connection: Any = None
        self._manager_subscription_ids: list[int] = []
        self._is_manager_subscribed = False
        self._session_unit_path: str | None = None
        self._session_properties_subscription_id = 0
        self._recheck_source_id = 0
        self._is_running = False
        self._is_trouble_logged = False
        self._unknown_reads_in_a_row = 0

    def start(self) -> str:
        """Subscribe to systemd, schedule the recheck, and return the session's state now; never raise.

        Returns
        -------
        str
            The session unit's ``ActiveState``; ``"inactive"`` when there is no unit, no manager or no bus (the
            recheck keeps trying); ``STATE_WHEN_UNKNOWN_AT_START`` when systemd did not answer.
        """
        loaded = load_gio()
        if loaded is None:
            LOGGER.warning("the tray cannot follow the session: PyGObject is missing")
            return INACTIVE_STATE
        self._gio, self._glib = loaded
        self._is_running = True
        self._recheck_source_id = self._glib.timeout_add_seconds(self._recheck_interval_s, self._recheck)
        state = self._refresh(is_first_read=True)
        return STATE_WHEN_UNKNOWN_AT_START if state is None else state

    def stop(self) -> None:
        """Stop every report: remove the recheck and each signal subscription, and unsubscribe from systemd."""
        self._is_running = False
        if self._recheck_source_id and self._glib is not None:
            self._glib.source_remove(self._recheck_source_id)
        self._recheck_source_id = 0
        if self._connection is None:
            return
        was_subscribed = self._is_manager_subscribed
        self._unsubscribe_from_signals()
        if was_subscribed:
            try:
                self._call(MANAGER_OBJECT_PATH, MANAGER_INTERFACE, "Unsubscribe", None)
            except _CallFailedError as err:
                LOGGER.debug("systemd's Unsubscribe failed: %s", err)
        self._connection = None

    def _unsubscribe_from_signals(self) -> None:
        """Drop every signal subscription on the connection, and forget the unit being followed."""
        self._drop_session_properties_subscription()
        if self._connection is not None:
            for subscription_id in self._manager_subscription_ids:
                self._connection.signal_unsubscribe(subscription_id)
        self._manager_subscription_ids = []
        self._is_manager_subscribed = False

    def _refresh(self, *, is_first_read: bool) -> str | None:
        """Connect and subscribe if needed, then read the session's state.

        Parameters
        ----------
        is_first_read
            Whether this is the read before the first show, where a manager missing from the bus means ``inactive``.

        Returns
        -------
        str or None
            The state (``inactive`` when there is no unit or bus, or, at the first read, no manager); None when
            systemd did not answer, or, after the first read, when ``Subscribe`` or ``GetUnit`` found no manager on
            the bus.
        """
        if self._connection is not None and self._connection.is_closed():
            self._unsubscribe_from_signals()
            self._connection = None
        if self._connection is None and not self._connect():
            return INACTIVE_STATE
        if not self._is_manager_subscribed:
            outcome = self._subscribe_to_manager()
            if outcome is _SubscribeOutcome.NO_MANAGER and is_first_read:
                return INACTIVE_STATE
            if outcome is not _SubscribeOutcome.SUBSCRIBED:
                # After the first read, a manager missing from the bus is one re-executing, as in ``GetUnit`` below.
                return None
        return self._read_session_state(is_first_read=is_first_read)

    def _connect(self) -> bool:
        """Connect to the bus and listen for ``UnitNew`` and ``UnitRemoved``; return False when there is no bus."""
        try:
            connection = connect(self._gio, self._bus_address)
        except self._glib.Error as err:
            self._log_trouble(err.message)
            return False
        self._connection = connection
        self._manager_subscription_ids = [
            connection.signal_subscribe(
                SYSTEMD_BUS_NAME,
                MANAGER_INTERFACE,
                signal_name,
                MANAGER_OBJECT_PATH,
                None,
                self._gio.DBusSignalFlags.NONE,
                callback,
            )  # fmt: skip
            for signal_name, callback in (("UnitNew", self._on_unit_new), ("UnitRemoved", self._on_unit_removed))
        ]
        return True

    def _subscribe_to_manager(self) -> _SubscribeOutcome:
        """Ask systemd to send this client its signals; ``AlreadySubscribed`` (an earlier call timed out) is success.

        Returns
        -------
        _SubscribeOutcome
            Subscribed, no manager on the bus, or no answer.
        """
        try:
            self._call(MANAGER_OBJECT_PATH, MANAGER_INTERFACE, "Subscribe", None)
        except _CallFailedError as err:
            if err.remote_error != ALREADY_SUBSCRIBED_ERROR:
                self._log_trouble(str(err))
                return _SubscribeOutcome.NO_MANAGER if err.is_no_unit else _SubscribeOutcome.NO_ANSWER
        self._is_manager_subscribed = True
        return _SubscribeOutcome.SUBSCRIBED

    def _log_trouble(self, reason: str) -> None:
        """Warn once per outage that systemd cannot be reached or does not answer; later ones log at debug level."""
        level = logging.DEBUG if self._is_trouble_logged else logging.WARNING
        LOGGER.log(level, "the tray cannot follow the session through systemd: %s", reason)
        self._is_trouble_logged = True

    def _call(self, path: str, interface: str, method: str, parameters: Any) -> Any:
        """Call a method on systemd's bus name, waiting at most ``CALL_TIMEOUT_MS``.

        Parameters
        ----------
        path
            The object path.
        interface
            The interface name.
        method
            The method name.
        parameters
            The arguments as a variant, or None.

        Returns
        -------
        Any
            The reply, a variant. A success ends the outage that ``_log_trouble`` warned about.

        Raises
        ------
        _CallFailedError
            When the call fails; ``remote_error`` names the D-Bus error.
        """
        if self._connection is None:
            raise _CallFailedError("", "not connected")
        try:
            reply = self._connection.call_sync(
                SYSTEMD_BUS_NAME, path, interface, method, parameters, None,
                self._gio.DBusCallFlags.NONE, CALL_TIMEOUT_MS, None,
            )  # fmt: skip
        except self._glib.Error as err:
            remote_error = self._gio.DBusError.get_remote_error(err) if self._gio.DBusError.is_remote_error(err) else ""
            if remote_error in ANSWERS_THAT_END_AN_OUTAGE:
                self._is_trouble_logged = False  # systemd answered, so it is reachable
            raise _CallFailedError(remote_error, f"{method}: {err.message}") from err
        self._is_trouble_logged = False
        return reply

    def _recheck(self) -> bool:
        """Schedule a read and report of the session's state, as a guard against a missed signal.

        The read and its report run together in one one-shot idle callback: a signal that arrives meanwhile is
        delivered after the report, so an older reading never overwrites a newer signal. A handler that raises ends
        only that callback, never this timeout.

        Returns
        -------
        bool
            True while the watch runs, to keep the timeout.
        """
        if not self._is_running:
            return False
        self._glib.idle_add(self._read_and_report_recheck)
        return True

    def _read_and_report_recheck(self) -> bool:
        """Read the session's state and report it with the transcriptions; return False to run only once.

        An unknown state is not reported, until ``UNKNOWN_READS_BEFORE_INACTIVE`` of them in a row: then the manager is
        taken to be gone, and ``inactive`` is reported, with a warning the first time.
        """
        if not self._is_running:
            return False
        state = self._refresh(is_first_read=False)
        if state is None:
            self._unknown_reads_in_a_row += 1
            if self._unknown_reads_in_a_row >= UNKNOWN_READS_BEFORE_INACTIVE:
                # Warned about once, when the cap is reached: a systemd that stays away would otherwise warn each time.
                is_cap_just_reached = self._unknown_reads_in_a_row == UNKNOWN_READS_BEFORE_INACTIVE
                level = logging.WARNING if is_cap_just_reached else logging.DEBUG
                LOGGER.log(
                    level,
                    "systemd did not answer %d rechecks in a row: taking the session as ended",
                    self._unknown_reads_in_a_row,
                )
                state = INACTIVE_STATE
        else:
            self._unknown_reads_in_a_row = 0
        if state is not None:
            self._on_session_state(state)
        self._on_transcriptions()
        return False

    def _read_session_state(self, *, is_first_read: bool) -> str | None:
        """Find the session unit through ``GetUnit``, follow its object, and read its state there.

        ``GetUnit`` comes first because it never loads a unit: ``Properties.Get`` on an unloaded unit's path makes
        systemd load a stub and send ``UnitNew`` again, which would loop.

        Parameters
        ----------
        is_first_read
            Whether this is the read before the first show. Only there does a manager missing from the bus mean
            ``inactive``, so that the resident shows at once; later it is a manager re-executing, and unknown.

        Returns
        -------
        str or None
            The state; ``inactive`` when there is no unit; None when systemd did not answer (every subscription stays).
        """
        try:
            reply = self._call(
                MANAGER_OBJECT_PATH, MANAGER_INTERFACE, "GetUnit", self._glib.Variant("(s)", (SESSION_UNIT_NAME,))
            )
        except _CallFailedError as err:
            is_manager_away_for_now = err.is_manager_missing and not is_first_read
            if err.is_no_unit and not is_manager_away_for_now:
                self._drop_session_properties_subscription()
                return INACTIVE_STATE
            self._log_trouble(str(err))
            return None
        unit_path = reply.unpack()[0]
        self._follow_unit_object(unit_path)
        return self._read_active_state(unit_path)

    def _follow_unit_object(self, unit_path: str) -> None:
        """Listen for ``PropertiesChanged`` on the session unit's object, replacing a subscription to another one."""
        if self._connection is None or unit_path == self._session_unit_path:
            return
        self._drop_session_properties_subscription()
        self._session_unit_path = unit_path
        self._session_properties_subscription_id = self._connection.signal_subscribe(
            SYSTEMD_BUS_NAME, DBUS_PROPERTIES_INTERFACE, "PropertiesChanged", unit_path, UNIT_INTERFACE,
            self._gio.DBusSignalFlags.NONE, self._on_session_properties_changed,
        )  # fmt: skip

    def _drop_session_properties_subscription(self) -> None:
        """Stop listening to the session unit's object, and forget its path."""
        if self._connection is not None and self._session_properties_subscription_id:
            self._connection.signal_unsubscribe(self._session_properties_subscription_id)
        self._session_properties_subscription_id = 0
        self._session_unit_path = None

    def _read_active_state(self, unit_path: str) -> str | None:
        """Read a unit's ``ActiveState`` with ``Properties.Get``; None when systemd did not answer."""
        parameters = self._glib.Variant("(ss)", (UNIT_INTERFACE, ACTIVE_STATE_PROPERTY))
        try:
            reply = self._call(unit_path, DBUS_PROPERTIES_INTERFACE, "Get", parameters)
        except _CallFailedError as err:
            self._log_trouble(str(err))
            return None
        return reply.unpack()[0]

    def _report_session_state_now(self) -> None:
        """Read the session's state through ``GetUnit`` and report it; report nothing when systemd did not answer."""
        state = self._read_session_state(is_first_read=False)
        if state is not None:
            self._report_answered_state(state)

    def _report_answered_state(self, state: str) -> None:
        """Report a state systemd gave, in a read's answer or a signal, and start the count of unknown reads again."""
        self._unknown_reads_in_a_row = 0
        self._on_session_state(state)

    def _on_unit_new(
        self, _connection: Any, _sender: str, _path: str, _interface: str, _signal: str, parameters: Any
    ) -> None:
        """Handle ``UnitNew``: a session unit is followed and its state reported; a transcription is reported.

        Parameters
        ----------
        parameters
            The signal's arguments: the unit name and its object path.
        """
        if not self._is_running:
            return
        unit_name, unit_path = parameters.unpack()
        if unit_name == SESSION_UNIT_NAME:
            # Listen on the signal's path first (subscribing loads nothing), so that no change is missed while the
            # state is read. If ``GetUnit`` then finds no unit, the subscription is dropped again.
            self._follow_unit_object(unit_path)
            self._report_session_state_now()
        elif _is_transcription_unit(unit_name):
            self._on_transcriptions()

    def _on_unit_removed(
        self, _connection: Any, _sender: str, _path: str, _interface: str, _signal: str, parameters: Any
    ) -> None:
        """Handle ``UnitRemoved``: the session unit's removal reports ``inactive``; a transcription is reported.

        The removal is systemd's answer, so it ends a run of rechecks that got none.

        Parameters
        ----------
        parameters
            The signal's arguments: the unit name and its object path.
        """
        if not self._is_running:
            return
        unit_name, _unit_path = parameters.unpack()
        if unit_name == SESSION_UNIT_NAME:
            self._drop_session_properties_subscription()
            self._report_answered_state(INACTIVE_STATE)
        elif _is_transcription_unit(unit_name):
            self._on_transcriptions()

    def _on_session_properties_changed(
        self, _connection: Any, _sender: str, _path: str, _interface: str, _signal: str, parameters: Any
    ) -> None:
        """Handle ``PropertiesChanged`` on the session unit: report a changed ``ActiveState``.

        A changed state is systemd's answer, so it ends a run of rechecks that got none. A state listed as invalidated
        is read again through ``GetUnit``, never with ``Get`` on the signal's path.

        Parameters
        ----------
        parameters
            The signal's arguments: the interface, the changed properties and the invalidated names.
        """
        if not self._is_running:
            return
        _changed_interface, changed_properties, invalidated_properties = parameters.unpack()
        if ACTIVE_STATE_PROPERTY in changed_properties:
            self._report_answered_state(changed_properties[ACTIVE_STATE_PROPERTY])
        elif ACTIVE_STATE_PROPERTY in invalidated_properties:
            self._report_session_state_now()
