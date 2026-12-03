"""``doctor``'s read-only questions to the session bus: is there a tray, a notification server, a screen-share portal.

PyGObject is loaded through ``session_bus.load_gio``, so the module itself imports without it. Each function takes the
bus's address so tests can ask a private bus; by default it asks the session bus.
"""

from __future__ import annotations

from duotape.session_bus import connect as _connect
from duotape.session_bus import load_gio as _load_gio
from duotape.tray_protocol import WATCHER_BUS_NAME, WATCHER_OBJECT_PATH, WATCHER_TIMEOUT_MS

DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
DBUS_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
BUS_CALL_TIMEOUT_MS = 2000
# The watcher's property saying whether any tray host draws icons; the tray icon itself asks the same.
HOST_REGISTERED_PROPERTY = "IsStatusNotifierHostRegistered"
# What the bus answers a call to a name nobody owns: with no watcher, there is no tray.
NAME_NOT_OWNED_ERRORS = frozenset(
    {"org.freedesktop.DBus.Error.ServiceUnknown", "org.freedesktop.DBus.Error.NameHasNoOwner"}
)
# Both libnotify and notify-send hand notifications to whoever owns this name.
NOTIFICATIONS_BUS_NAME = "org.freedesktop.Notifications"
# OBS's PipeWire screen capture asks the desktop for the screen through this portal.
PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST_PORTAL_INTERFACE = "org.freedesktop.portal.ScreenCast"
# Long enough for the portal to be started on demand, as it is when OBS asks for the screen.
PORTAL_CALL_TIMEOUT_MS = 5000


def read_tray_host_presence(bus_address: str | None = None) -> bool | None:
    """Return whether a tray shows icons, or None when that cannot be told.

    A watcher can run with no host drawing icons; the tray icon then gives up, so this check does too.

    Parameters
    ----------
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.

    Returns
    -------
    bool or None
        True when a StatusNotifierWatcher runs and reports a registered host; False when no watcher runs, or it
        reports no host; None without PyGObject or a bus, or when the watcher does not answer.
    """
    modules = _load_gio()
    if modules is None:
        return None
    gio, glib = modules
    try:
        connection = _connect(gio, bus_address)
    except glib.Error:
        return None
    try:
        reply = connection.call_sync(
            WATCHER_BUS_NAME, WATCHER_OBJECT_PATH, DBUS_PROPERTIES_INTERFACE, "Get",
            glib.Variant("(ss)", (WATCHER_BUS_NAME, HOST_REGISTERED_PROPERTY)), glib.VariantType("(v)"),
            gio.DBusCallFlags.NO_AUTO_START, WATCHER_TIMEOUT_MS, None,
        )  # fmt: skip
    except glib.Error as err:
        remote_error = gio.DBusError.get_remote_error(err) if gio.DBusError.is_remote_error(err) else ""
        return False if remote_error in NAME_NOT_OWNED_ERRORS else None
    return reply.unpack()[0] is True


def tray_host_present(bus_address: str | None = None) -> bool:
    """Return whether a tray shows icons, as ``read_tray_host_presence`` says; an answer that cannot be told is no.

    Parameters
    ----------
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.
    """
    return read_tray_host_presence(bus_address) is True


def notification_server_present(bus_address: str | None = None) -> bool:
    """Return whether a notification server runs, or is installed for the bus to start on the first notification.

    Nothing is started: the bus is asked who owns the name, then which names it could start.
    """
    modules = _load_gio()
    if modules is None:
        return False
    gio, glib = modules
    try:
        connection = _connect(gio, bus_address)
        owner_reply = connection.call_sync(
            DBUS_BUS_NAME, DBUS_OBJECT_PATH, DBUS_BUS_NAME, "NameHasOwner",
            glib.Variant("(s)", (NOTIFICATIONS_BUS_NAME,)), glib.VariantType("(b)"),
            gio.DBusCallFlags.NONE, BUS_CALL_TIMEOUT_MS, None,
        )  # fmt: skip
        if owner_reply.unpack()[0]:
            return True
        activatable_reply = connection.call_sync(
            DBUS_BUS_NAME, DBUS_OBJECT_PATH, DBUS_BUS_NAME, "ListActivatableNames",
            None, glib.VariantType("(as)"), gio.DBusCallFlags.NONE, BUS_CALL_TIMEOUT_MS, None,
        )  # fmt: skip
    except glib.Error:
        return False
    return NOTIFICATIONS_BUS_NAME in activatable_reply.unpack()[0]


def read_screencast_portal_version(bus_address: str | None = None) -> int | None:
    """Return the version of the desktop's ScreenCast portal, or None when no portal answers."""
    modules = _load_gio()
    if modules is None:
        return None
    gio, glib = modules
    try:
        reply = _connect(gio, bus_address).call_sync(
            PORTAL_BUS_NAME, PORTAL_OBJECT_PATH, DBUS_PROPERTIES_INTERFACE, "Get",
            glib.Variant("(ss)", (SCREENCAST_PORTAL_INTERFACE, "version")), glib.VariantType("(v)"),
            gio.DBusCallFlags.NONE, PORTAL_CALL_TIMEOUT_MS, None,
        )  # fmt: skip
    except glib.Error:
        return None
    portal_version = reply.unpack()[0]
    return portal_version if isinstance(portal_version, int) else None
