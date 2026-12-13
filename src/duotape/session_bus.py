"""duotape's connection to the session bus, outside the supervisor's tray: PyGObject is imported in ``load_gio`` only.

The rest of duotape imports this module without PyGObject; ``load_gio`` returns None when it is missing.
"""

from __future__ import annotations

from typing import Any

# The freedesktop names that more than one module calls on the bus: the message bus itself, its standard Properties
# interface, and the desktop portal.
DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
DBUS_PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
PORTAL_BUS_NAME = "org.freedesktop.portal.Desktop"
PORTAL_OBJECT_PATH = "/org/freedesktop/portal/desktop"


def load_gio() -> tuple[Any, Any] | None:
    """Return PyGObject's Gio and GLib, or None when PyGObject is missing."""
    try:
        import gi

        gi.require_version("Gio", "2.0")
        from gi.repository import Gio, GLib
    except (ImportError, ValueError):
        return None
    return Gio, GLib


def is_pygobject_available() -> bool:
    """Return whether PyGObject can be imported.

    Returns
    -------
    bool
        True when ``load_gio`` finds PyGObject.
    """
    return load_gio() is not None


def connect(gio: Any, bus_address: str | None) -> Any:
    """Return a connection to the session bus, or to the bus at ``bus_address``.

    Parameters
    ----------
    gio
        PyGObject's Gio, from ``load_gio``.
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.

    Raises
    ------
    GLib.Error
        If the bus cannot be reached.
    """
    if bus_address is None:
        return gio.bus_get_sync(gio.BusType.SESSION, None)
    connection_flags = gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
    return gio.DBusConnection.new_for_address_sync(bus_address, connection_flags, None, None)
