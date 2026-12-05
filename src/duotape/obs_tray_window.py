"""Show OBS's main window through its own tray menu, so OBS can then be closed cleanly.

OBS 32.1 started with ``--minimize-to-tray`` ignores every close request while its window is hidden: neither SIGINT
nor its tray menu's Exit does anything (seen 2026-11-24). SIGTERM does close it, but through a bare ``quit()`` that
segfaults on the way out. Once the window is shown, SIGINT runs the close button's code and OBS exits cleanly, so
duotape clicks "Show" in OBS's StatusNotifierItem menu before stopping it. When the control script has prepared the
hidden window for close, duotape clicks it only if OBS stays open after SIGINT (``obs_backend.py``).

The menu is in OBS's language, so the labels come from OBS's own translation files, all languages at once. An item
is clicked only when it is the one top-level item with a "Show" label and no item has a "Hide" label.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, Protocol

from duotape.obs_installation import ENGLISH_TRAY_LABELS, TrayLabels, find_obs_locale_dir, read_tray_labels
from duotape.systemd_units import OBS_UNIT, UnitError, unit_main_pid
from duotape.tray_protocol import (
    CLICKED_EVENT,
    MENU_INTERFACE,
    SNI_INTERFACE,
    SNI_OBJECT_PATH,
    WATCHER_BUS_NAME,
    WATCHER_OBJECT_PATH,
    WATCHER_TIMEOUT_MS,
)

LOGGER = logging.getLogger(__name__)
MNEMONIC_MARKER = "_"
DBUS_BUS_NAME = "org.freedesktop.DBus"
DBUS_OBJECT_PATH = "/org/freedesktop/DBus"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
ROOT_MENU_ID = 0
TOP_LEVEL_ONLY_DEPTH = 1
GNOME_ADDRESS_SEPARATOR = "@"


class TrayBusError(RuntimeError):
    """Raised when the session bus cannot be used: PyGObject is missing, or the bus cannot be reached."""


class TrayMenuBus(Protocol):
    """The session-bus calls needed to find and click an item in another application's tray menu."""

    def registered_items(self) -> list[str]:
        """Return the tray watcher's item addresses (see ``parse_item_address`` for their forms)."""
        ...

    def owner_process_id(self, bus_name: str) -> int | None:
        """Return the process ID that owns a bus name."""
        ...

    def menu_path(self, bus_name: str, item_path: str) -> str | None:
        """Return the object path of a tray item's dbusmenu."""
        ...

    def top_level_menu_items(self, bus_name: str, menu_path: str) -> list[tuple[int, str]]:
        """Return the ``(id, label)`` of each top-level menu item."""
        ...

    def click(self, bus_name: str, menu_path: str, item_id: int) -> None:
        """Send a menu item the event a mouse click would."""
        ...


def parse_item_address(address: str) -> tuple[str, str]:
    """Split a tray watcher entry into its bus name and object path (the default path when it has none).

    Watchers write ``bus_name/object/path`` (KDE), ``bus_name@/object/path`` (GNOME's AppIndicator extension) or a
    bare ``bus_name``.
    """
    bus_name, separator, path_without_slash = address.partition("/")
    if not separator:
        return bus_name, SNI_OBJECT_PATH
    return bus_name.removesuffix(GNOME_ADDRESS_SEPARATOR), f"/{path_without_slash}"


def _find_process_item(tray_bus: TrayMenuBus, process_id: int) -> tuple[str, str] | None:
    for address in tray_bus.registered_items():
        bus_name, item_path = parse_item_address(address)
        if tray_bus.owner_process_id(bus_name) == process_id:
            return bus_name, item_path
    return None


def show_obs_window_from_tray(
    process_id: int | None, tray_bus: TrayMenuBus, labels: TrayLabels = ENGLISH_TRAY_LABELS
) -> bool:
    """Click "Show" in the tray menu of the OBS process, if its window is hidden there.

    Parameters
    ----------
    process_id
        OBS's process ID (None when OBS is not running).
    tray_bus
        The session-bus calls.
    labels
        The "Show" and "Hide" labels in every language read from OBS's translation files.

    Returns
    -------
    bool
        True when "Show" was clicked, so the caller should give the window a moment to appear. False when there was
        nothing to do: no OBS, no tray item (OBS then starts with its window shown), a window that is already shown,
        or a menu without exactly one known "Show" label (nothing unknown is ever clicked).
    """
    if process_id is None:
        return False
    obs_item = _find_process_item(tray_bus, process_id)
    if obs_item is None:
        return False
    bus_name, item_path = obs_item
    menu_path = tray_bus.menu_path(bus_name, item_path)
    if menu_path is None:
        return False
    menu_items = [
        (item_id, label.replace(MNEMONIC_MARKER, ""))
        for item_id, label in tray_bus.top_level_menu_items(bus_name, menu_path)
    ]
    if any(label in labels.hide for _item_id, label in menu_items):
        return False
    show_item_ids = [item_id for item_id, label in menu_items if label in labels.show]
    if len(show_item_ids) != 1:
        menu_labels = [label for _item_id, label in menu_items]
        LOGGER.warning("OBS's tray menu has no single 'Show' item (%s); closing OBS without showing it", menu_labels)
        return False
    tray_bus.click(bus_name, menu_path, show_item_ids[0])
    return True


class GioTrayMenuBus:
    """The session-bus calls of ``TrayMenuBus``, made with Gio; a failed call is logged and reads as "not found".

    PyGObject is imported here, when an instance is made, and not by the module: the module is loaded by everything
    that loads the OBS backend, which must work without PyGObject.

    Raises
    ------
    TrayBusError
        From the constructor, when PyGObject is missing or the session bus cannot be reached.
    """

    def __init__(self) -> None:
        try:
            import gi

            gi.require_version("Gio", "2.0")
            gi.require_version("GLib", "2.0")
            from gi.repository import Gio, GLib
        except (ImportError, ValueError) as err:
            raise TrayBusError(f"PyGObject is not available: {err}") from err
        self._gio = Gio
        self._glib = GLib
        try:
            self._connection = Gio.bus_get_sync(Gio.BusType.SESSION, None)
        except GLib.Error as err:
            raise TrayBusError(f"the session bus cannot be reached: {err.message}") from err

    def _call(
        self, bus_name: str, object_path: str, interface: str, method: str, parameters: Any, reply_type: str
    ) -> Any:
        try:
            reply = self._connection.call_sync(
                bus_name, object_path, interface, method, parameters, self._glib.VariantType(reply_type),
                self._gio.DBusCallFlags.NONE, WATCHER_TIMEOUT_MS, None,
            )  # fmt: skip
        except self._glib.Error as err:
            LOGGER.warning("D-Bus call %s.%s on %s failed: %s", interface, method, bus_name, err.message)
            return None
        return reply.unpack()

    def _get_property(self, bus_name: str, object_path: str, interface: str, property_name: str) -> Any:
        parameters = self._glib.Variant("(ss)", (interface, property_name))
        reply = self._call(bus_name, object_path, PROPERTIES_INTERFACE, "Get", parameters, "(v)")
        return None if reply is None else reply[0]

    def registered_items(self) -> list[str]:
        """Return the tray watcher's item addresses."""
        watcher_property = "RegisteredStatusNotifierItems"
        items = self._get_property(WATCHER_BUS_NAME, WATCHER_OBJECT_PATH, WATCHER_BUS_NAME, watcher_property)
        return list(items or [])

    def owner_process_id(self, bus_name: str) -> int | None:
        """Return the process ID that owns a bus name."""
        parameters = self._glib.Variant("(s)", (bus_name,))
        reply = self._call(
            DBUS_BUS_NAME, DBUS_OBJECT_PATH, DBUS_BUS_NAME, "GetConnectionUnixProcessID", parameters, "(u)"
        )
        return None if reply is None else int(reply[0])

    def menu_path(self, bus_name: str, item_path: str) -> str | None:
        """Return the object path of a tray item's dbusmenu."""
        menu_path = self._get_property(bus_name, item_path, SNI_INTERFACE, "Menu")
        return str(menu_path) if menu_path else None

    def top_level_menu_items(self, bus_name: str, menu_path: str) -> list[tuple[int, str]]:
        """Return the ``(id, label)`` of each top-level menu item."""
        parameters = self._glib.Variant("(iias)", (ROOT_MENU_ID, TOP_LEVEL_ONLY_DEPTH, ["label"]))
        reply = self._call(bus_name, menu_path, MENU_INTERFACE, "GetLayout", parameters, "(u(ia{sv}av))")
        if reply is None:
            return []
        _revision, (_root_id, _root_properties, children) = reply
        return [(int(item_id), str(properties.get("label", ""))) for item_id, properties, _grandchildren in children]

    def click(self, bus_name: str, menu_path: str, item_id: int) -> None:
        """Send a menu item the event a mouse click would."""
        no_event_data = self._glib.Variant("i", 0)
        no_timestamp = 0
        parameters = self._glib.Variant("(isvu)", (item_id, CLICKED_EVENT, no_event_data, no_timestamp))
        self._call(bus_name, menu_path, MENU_INTERFACE, "Event", parameters, "()")


def show_obs_unit_window(
    unit: str = OBS_UNIT,
    *,
    read_main_pid: Callable[[str], int | None] = unit_main_pid,
    connect_tray_bus: Callable[[], TrayMenuBus] = GioTrayMenuBus,
) -> bool:
    """Show the hidden window of the OBS running in ``unit``; return whether "Show" was clicked.

    Parameters
    ----------
    unit
        The systemd user unit OBS runs in.
    read_main_pid
        Reads the unit's main process ID.
    connect_tray_bus
        Connects to the session bus for the tray menu calls.

    Returns
    -------
    bool
        Whether "Show" was clicked, with labels read from the installed OBS's translation files.
    """
    try:
        process_id = read_main_pid(unit)
    except UnitError as err:
        LOGGER.warning("cannot show OBS's window before closing it: %s", err)
        return False
    if process_id is None:
        return False
    return show_obs_process_window(process_id, connect_tray_bus=connect_tray_bus)


def show_obs_process_window(process_id: int, *, connect_tray_bus: Callable[[], TrayMenuBus] = GioTrayMenuBus) -> bool:
    """Show the hidden window of the OBS with this process ID; return whether "Show" was clicked.

    Parameters
    ----------
    process_id
        OBS's process ID.
    connect_tray_bus
        Connects to the session bus for the tray menu calls.

    Returns
    -------
    bool
        Whether "Show" was clicked, with labels read from the installed OBS's translation files.
    """
    try:
        tray_bus = connect_tray_bus()
    except TrayBusError as err:
        LOGGER.warning("cannot show OBS's window before closing it: %s", err)
        return False
    return show_obs_window_from_tray(process_id, tray_bus, read_tray_labels(find_obs_locale_dir()))
