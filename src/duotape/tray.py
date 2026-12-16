"""A StatusNotifierItem tray icon with a dbusmenu menu, served over D-Bus with Gio (no extra libraries).

It works wherever a StatusNotifierItem host runs: KDE Plasma, waybar and other bars, and GNOME with the
AppIndicator extension. The protocol surface (properties, ``GetLayout``, ``Event``, ``LayoutUpdated``) follows the
freedesktop StatusNotifierItem and libdbusmenu specifications, as tapeback's tray does.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402  (versions must be required first)

from duotape.package_data import ICON_RECORDING  # noqa: E402
from duotape.session_bus import DBUS_PROPERTIES_INTERFACE, connect  # noqa: E402
from duotape.tray_menu import (  # noqa: E402
    MenuItem,
    MenuNode,
    build_layout,
    find_menu_node,
    menu_nodes,
    submenu_item_ids,
    trim_layout_depth,
)
from duotape.tray_protocol import (  # noqa: E402
    CLICKED_EVENT,
    DBUSMENU_VERSION,
    FIRST_EXPORT_NUMBER,
    MENU_INTERFACE,
    MENU_OBJECT_PATH,
    MILLISECONDS_PER_SECOND,
    ROOT_MENU_ID,
    SNI_BUS_NAME_PREFIX,
    SNI_INTERFACE,
    SNI_OBJECT_PATH,
    WATCHER_BUS_NAME,
    WATCHER_OBJECT_PATH,
    WATCHER_TIMEOUT_MS,
)

LOGGER = logging.getLogger(__name__)

HOST_REGISTERED_SIGNAL = "StatusNotifierHostRegistered"

# GNOME's watcher may hold its reply to RegisterStatusNotifierItem until the shell has finished starting, which can
# outlast WATCHER_TIMEOUT_MS; nothing announces the watcher again then, so a failed registration is retried. Six
# retries five seconds apart span 30 s, beyond the 20 s the resident tray app waits for a tray (and each timed-out
# attempt adds its own 3 s).
REGISTER_RETRY_INTERVAL_S = 5.0
REGISTER_RETRY_LIMIT = 6
INVALID_ARGS_ERROR = "org.freedesktop.DBus.Error.InvalidArgs"
UNKNOWN_METHOD_ERROR = "org.freedesktop.DBus.Error.UnknownMethod"

INTROSPECTION_XML = f"""
<node>
  <interface name="{SNI_INTERFACE}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconThemePath" type="s" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/>
    </method>
    <method name="ContextMenu"><arg name="x" type="i" direction="in"/><arg name="y" type="i" direction="in"/></method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/><arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus"><arg name="status" type="s"/></signal>
  </interface>
  <interface name="{MENU_INTERFACE}">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{{sv}}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{{sv}})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/><arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/><arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/><arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/><arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/><arg name="needUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/><arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{{sv}})"/><arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated"><arg name="revision" type="u"/><arg name="parent" type="i"/></signal>
  </interface>
</node>
"""


def _to_variant(value: object) -> GLib.Variant:
    if isinstance(value, bool):
        return GLib.Variant("b", value)
    if isinstance(value, int):
        return GLib.Variant("i", value)
    return GLib.Variant("s", str(value))


def _properties_variant_dict(properties: dict[str, object]) -> dict[str, GLib.Variant]:
    return {name: _to_variant(value) for name, value in properties.items()}


def _layout_variant_tuple(node: MenuNode) -> tuple:
    node_id, properties, children = node
    child_variants = [GLib.Variant("(ia{sv}av)", _layout_variant_tuple(child)) for child in children]
    return (node_id, _properties_variant_dict(properties), child_variants)


class TrayIcon:
    """A tray icon: an icon in the panel and the menu it is given.

    Parameters
    ----------
    icon_theme_path
        The folder holding duotape's tray icons (``duotape-recording.svg`` and friends).
    item_id
        The StatusNotifierItem ``Id``: ``SESSION_ITEM_ID`` for the session's icon, ``RESIDENT_ITEM_ID`` for the
        resident tray app's.
    on_menu_item
        Called with the menu item id when the user clicks a menu entry.
    on_host_lost
        Called when the tray watcher disappears mid-session (the icon is gone; another indicator must take over).
    on_host_returned
        Called each time the icon comes back onto the bus after being off it, once a host shows it: after a
        ``show()`` that did not manage it (a watcher or a host that came later, or a registration retried), and after
        the tray watcher was lost and returned.
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.
    register_retry_interval_s
        The wait between attempts when the watcher fails a registration; tests give a short one.
    refresh_menu
        Called when a host asks about the root menu (``AboutToShow`` for id 0) and returns the menu as it should be
        now; when it differs from the one served, the menu is replaced and the host is told to fetch it again. The
        session's icon gives none; the resident's does, because its menu depends on files that change unseen.
    first_export_number
        The number the first export's bus name takes. A process that replaces itself with ``os.execv`` keeps its pid,
        so its next icon starts after the last number used (``next_export_number``), not at 1.
    """

    def __init__(
        self,
        icon_theme_path: Path,
        *,
        item_id: str,
        on_menu_item: Callable[[int], None],
        on_host_lost: Callable[[], None] | None = None,
        on_host_returned: Callable[[], None] | None = None,
        bus_address: str | None = None,
        register_retry_interval_s: float = REGISTER_RETRY_INTERVAL_S,
        refresh_menu: Callable[[], Sequence[MenuItem]] | None = None,
        first_export_number: int = FIRST_EXPORT_NUMBER,
    ) -> None:
        self._icon_theme_path = icon_theme_path
        self._item_id = item_id
        self._on_menu_item = on_menu_item
        self._on_host_lost = on_host_lost
        self._on_host_returned = on_host_returned
        self._bus_address = bus_address
        self._register_retry_interval_s = register_retry_interval_s
        self._refresh_menu = refresh_menu
        # The pending retry's main-loop source (0 when none), and how many retries a failure may still schedule.
        self._register_retry_source_id = 0
        self._register_retries_left = REGISTER_RETRY_LIMIT
        self._watcher_watch_id = 0
        self._icon_name = ICON_RECORDING
        self._tooltip = "duotape"
        self._menu: list[MenuItem] = []
        self._revision = 1
        self._connection: Gio.DBusConnection | None = None
        self._registration_ids: list[int] = []
        self._bus_name_id = 0
        # Counts the exports; each one takes a name of its own, because a host remembers a name it saw leave.
        self._export_count = first_export_number - 1
        self._bus_name = ""
        self._host_registered_subscription_id = 0
        # True while the icon is exported, registered and a host is there to draw it.
        self._is_shown = False
        # True once the current watcher took a registration. An optimisation only: the watching reports a watcher that
        # is already there as appearing, and this saves one register-and-withdraw cycle (and one bus name number) when
        # show() met a watcher without a host. The icon is never exported twice because of ``_is_shown`` and
        # ``_export_and_register`` unexporting first.
        self._has_registered_with_current_watcher = False

    @property
    def next_export_number(self) -> int:
        """The number the next export's bus name will take; a process that re-executes itself hands it on."""
        return self._export_count + 1

    def show(self) -> bool:
        """Publish the icon and keep watching the tray watcher; return whether a tray host shows the icon now.

        When there is no tray yet (or a watcher without a host), return False and log why; the watching goes on, and
        ``on_host_returned`` is called when the icon comes onto the bus later. After the watcher goes away the icon is
        taken off the bus and ``on_host_lost`` is called; when the watcher returns, the icon is exported again under a
        new bus name.

        Returns
        -------
        bool
            True when the icon is on the bus and a tray host shows it.
        """
        self.hide()
        self._register_retries_left = REGISTER_RETRY_LIMIT
        try:
            connection = connect(Gio, self._bus_address)
        except GLib.Error as err:
            LOGGER.warning("no tray icon: %s", err.message)
            return False
        self._connection = connection
        # Listen before the first export: a host that registers while the export is under way must not be missed. The
        # callbacks run later on the main loop, never inside show().
        self._host_registered_subscription_id = connection.signal_subscribe(
            WATCHER_BUS_NAME, WATCHER_BUS_NAME, HOST_REGISTERED_SIGNAL, WATCHER_OBJECT_PATH, None,
            Gio.DBusSignalFlags.NONE, self._on_host_registered_signal,
        )  # fmt: skip
        self._watcher_watch_id = Gio.bus_watch_name_on_connection(
            connection, WATCHER_BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            self._on_watcher_appeared, self._on_watcher_vanished,
        )  # fmt: skip
        self._is_shown = self._export_and_register()
        return self._is_shown

    def _export_and_register(self) -> bool:
        """Export the icon under the next numbered bus name and register it; leave nothing exported on failure.

        Returns
        -------
        bool
            True when the watcher took the icon and a host is registered to draw it.
        """
        if self._connection is None:
            return False
        self._unexport()  # an export never registers the same paths twice
        self._export_count += 1
        self._bus_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-{self._export_count}"
        try:
            self._export_objects(self._connection)
        except GLib.Error as err:
            LOGGER.warning("no tray icon: %s", err.message)
            self._unexport()
            return False
        self._bus_name_id = Gio.bus_own_name_on_connection(
            self._connection, self._bus_name, Gio.BusNameOwnerFlags.NONE, None, None
        )
        try:
            self._connection.call_sync(
                WATCHER_BUS_NAME, WATCHER_OBJECT_PATH, WATCHER_BUS_NAME, "RegisterStatusNotifierItem",
                GLib.Variant("(s)", (self._bus_name,)), None, Gio.DBusCallFlags.NONE, WATCHER_TIMEOUT_MS, None,
            )  # fmt: skip
        except GLib.Error as err:
            LOGGER.warning("no tray icon: %s", err.message)
            self._unexport()
            if not err.matches(Gio.dbus_error_quark(), Gio.DBusError.SERVICE_UNKNOWN):
                self._schedule_register_retry()  # a watcher is there but did not take the icon (yet)
            return False
        self._has_registered_with_current_watcher = True
        if not self._is_host_registered():
            # A watcher can run without any host drawing icons; then nothing would be visible.
            LOGGER.warning("no tray icon: a tray watcher runs but no tray host shows icons")
            self._unexport()
            return False
        return True

    def _export_objects(self, connection: Gio.DBusConnection) -> None:
        """Register the item's and the menu's objects on ``connection``; raise ``GLib.Error`` if one is refused."""
        node_info = Gio.DBusNodeInfo.new_for_xml(INTROSPECTION_XML)
        for interface_info, object_path in zip(node_info.interfaces, (SNI_OBJECT_PATH, MENU_OBJECT_PATH), strict=True):
            registration_id = connection.register_object(
                object_path, interface_info, self._handle_method_call, self._handle_get_property, None
            )
            self._registration_ids.append(registration_id)

    def _unexport(self) -> None:
        """Unregister both objects and release the bus name; harmless when nothing is exported."""
        if self._connection is not None:
            for registration_id in self._registration_ids:
                self._connection.unregister_object(registration_id)
        self._registration_ids.clear()
        if self._bus_name_id:
            Gio.bus_unown_name(self._bus_name_id)
            self._bus_name_id = 0

    def _is_host_registered(self) -> bool:
        if self._connection is None:
            return False
        try:
            reply = self._connection.call_sync(
                WATCHER_BUS_NAME, WATCHER_OBJECT_PATH, DBUS_PROPERTIES_INTERFACE, "Get",
                GLib.Variant("(ss)", (WATCHER_BUS_NAME, "IsStatusNotifierHostRegistered")),
                None, Gio.DBusCallFlags.NONE, WATCHER_TIMEOUT_MS, None,
            )  # fmt: skip
        except GLib.Error as err:
            LOGGER.warning("cannot ask the tray watcher for a host: %s", err.message)
            return False
        return bool(reply.unpack()[0])

    def _on_watcher_appeared(self, _connection: Gio.DBusConnection, _name: str, _owner: str) -> None:
        """Export the icon when the watcher appears, unless show() already registered with it."""
        if not self._has_registered_with_current_watcher:
            self._bring_icon_back()

    def _on_host_registered_signal(self, *_signal_arguments: object) -> None:
        """Export the icon when the watcher announces a host, unless the icon is already shown."""
        self._bring_icon_back()

    def _schedule_register_retry(self) -> None:
        """Try to export and register again after the retry interval, unless the retries are used up or one waits."""
        if self._register_retry_source_id or self._register_retries_left <= 0:
            return
        self._register_retries_left -= 1
        interval_ms = round(self._register_retry_interval_s * MILLISECONDS_PER_SECOND)
        self._register_retry_source_id = GLib.timeout_add(interval_ms, self._retry_registration)

    def _retry_registration(self) -> bool:
        """Run one scheduled retry; a failure schedules the next one."""
        self._register_retry_source_id = 0
        self._try_to_bring_icon_back()
        return GLib.SOURCE_REMOVE

    def _cancel_register_retry(self) -> None:
        """Drop the pending retry, if any."""
        if self._register_retry_source_id:
            GLib.source_remove(self._register_retry_source_id)
            self._register_retry_source_id = 0

    def _bring_icon_back(self) -> None:
        """Start a fresh attempt to export the icon again when a host may now show it (the watcher or a host came).

        A pending retry is dropped, and the attempt gets the full number of retries.
        """
        self._cancel_register_retry()
        self._register_retries_left = REGISTER_RETRY_LIMIT
        self._try_to_bring_icon_back()

    def _try_to_bring_icon_back(self) -> None:
        """Export the icon again and report the return; do nothing while it is already shown."""
        if self._connection is None or self._is_shown:
            return
        self._is_shown = self._export_and_register()
        if self._is_shown and self._on_host_returned is not None:
            self._on_host_returned()

    def _on_watcher_vanished(self, _connection: Gio.DBusConnection, _name: str) -> None:
        self._has_registered_with_current_watcher = False
        self._cancel_register_retry()
        # The watching also reports a watcher that was never there; only a shown icon has anything to lose.
        if not self._is_shown:
            return
        LOGGER.warning("the tray watcher went away; the icon is taken off the bus")
        self._is_shown = False
        self._unexport()
        if self._on_host_lost is not None:
            self._on_host_lost()

    def set_state(self, icon_name: str, tooltip: str, menu: Sequence[MenuItem]) -> None:
        """Change the icon, its tooltip and the menu.

        ``LayoutUpdated`` is emitted, with a new revision, only when the menu's items differ from the last ones served.

        Parameters
        ----------
        icon_name
            The icon to show.
        tooltip
            The icon's tooltip.
        menu
            The menu's items, top to bottom.
        """
        icon_changed = icon_name != self._icon_name
        self._icon_name, self._tooltip = icon_name, tooltip
        if self._connection is None or not self._registration_ids:
            self._menu = list(menu)
            return
        if icon_changed:
            self._emit(SNI_OBJECT_PATH, SNI_INTERFACE, "NewIcon", None)
        self._emit(SNI_OBJECT_PATH, SNI_INTERFACE, "NewToolTip", None)
        self._serve_menu(menu)

    def _serve_menu(self, menu: Sequence[MenuItem]) -> bool:
        """Serve ``menu``; when it differs from the last one, raise the revision and emit ``LayoutUpdated``.

        ``LayoutUpdated`` names the root, then each submenu that both the old and the new menu have. KDE Plasma
        fetches only the parent a ``LayoutUpdated`` names, one level deep, and never fetches a submenu it has opened
        again on its own, so a change inside a submenu would otherwise stay unseen there. A submenu new to the menu
        comes with the root's fetch. Hosts that fetch the whole tree (GNOME, libdbusmenu) fetch it once more at most.

        Returns
        -------
        bool
            Whether the menu differed from the one served before.
        """
        menu = list(menu)
        is_menu_changed = menu != self._menu
        shared_submenu_ids = submenu_item_ids(self._menu) & submenu_item_ids(menu)
        self._menu = menu
        if is_menu_changed:
            self._revision += 1
            for parent_id in (ROOT_MENU_ID, *sorted(shared_submenu_ids)):
                layout_update = GLib.Variant("(ui)", (self._revision, parent_id))
                self._emit(MENU_OBJECT_PATH, MENU_INTERFACE, "LayoutUpdated", layout_update)
        return is_menu_changed

    def _refresh_root_menu(self) -> bool:
        """Rebuild the menu through ``refresh_menu`` (when given); return whether it changed and must be fetched.

        A menu that cannot be read (``OSError``, ``ValueError``) is logged and counts as unchanged.
        """
        if self._refresh_menu is None:
            return False
        try:
            menu = self._refresh_menu()
        except (OSError, ValueError) as err:
            # The host waits for an answer: say "nothing new" and keep the menu served now.
            LOGGER.warning("could not rebuild the menu: %s", err)
            return False
        return self._serve_menu(menu)

    def hide(self) -> None:
        """Stop watching the tray, drop a pending retry and take the icon off the bus; harmless when not shown."""
        self._cancel_register_retry()
        if self._watcher_watch_id:
            Gio.bus_unwatch_name(self._watcher_watch_id)
            self._watcher_watch_id = 0
        if self._connection is not None and self._host_registered_subscription_id:
            self._connection.signal_unsubscribe(self._host_registered_subscription_id)
        self._host_registered_subscription_id = 0
        self._unexport()
        self._is_shown = False
        self._has_registered_with_current_watcher = False
        self._connection = None

    def _emit(self, object_path: str, interface: str, signal_name: str, parameters: GLib.Variant | None) -> None:
        if self._connection is None or not self._registration_ids:
            return
        try:
            self._connection.emit_signal(None, object_path, interface, signal_name, parameters)
        except GLib.Error as err:
            LOGGER.debug("could not emit %s: %s", signal_name, err.message)

    def _sni_property(self, name: str) -> GLib.Variant | None:
        tooltip = ("", [], self._tooltip, "")
        values = {
            "Category": GLib.Variant("s", "ApplicationStatus"),
            "Id": GLib.Variant("s", self._item_id),
            "Title": GLib.Variant("s", "duotape"),
            "Status": GLib.Variant("s", "Active"),
            "WindowId": GLib.Variant("i", 0),
            "IconName": GLib.Variant("s", self._icon_name),
            "IconThemePath": GLib.Variant("s", str(self._icon_theme_path)),
            "OverlayIconName": GLib.Variant("s", ""),
            "AttentionIconName": GLib.Variant("s", ""),
            "ToolTip": GLib.Variant("(sa(iiay)ss)", tooltip),
            "ItemIsMenu": GLib.Variant("b", True),
            "Menu": GLib.Variant("o", MENU_OBJECT_PATH),
        }
        return values.get(name)

    def _menu_property(self, name: str) -> GLib.Variant | None:
        values = {
            "Version": GLib.Variant("u", DBUSMENU_VERSION),
            "TextDirection": GLib.Variant("s", "ltr"),
            "Status": GLib.Variant("s", "normal"),
            "IconThemePath": GLib.Variant("as", [str(self._icon_theme_path)]),
        }
        return values.get(name)

    def _handle_get_property(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        interface_name: str,
        property_name: str,
    ) -> GLib.Variant | None:
        """Answer a D-Bus property read on the item's or the menu's object.

        Parameters
        ----------
        _connection, _sender, _object_path
            Where the read came from; every object answers it the same way.
        interface_name
            The item's interface, or else the menu's.
        property_name
            The property asked for.

        Returns
        -------
        GLib.Variant | None
            The property's value; None for a property the interface does not have.
        """
        if interface_name == SNI_INTERFACE:
            return self._sni_property(property_name)
        return self._menu_property(property_name)

    def _handle_method_call(
        self,
        _connection: Gio.DBusConnection,
        _sender: str,
        _object_path: str,
        interface_name: str,
        method_name: str,
        parameters: GLib.Variant,
        invocation: Gio.DBusMethodInvocation,
    ) -> None:
        """Answer a D-Bus method call on the item's or the menu's object, through ``invocation``.

        Parameters
        ----------
        _connection, _sender, _object_path
            Where the call came from; every object answers it the same way.
        interface_name
            The item's interface, or else the menu's.
        method_name
            The method called.
        parameters
            The call's arguments, as a tuple variant.
        invocation
            Takes the reply, or the D-Bus error.
        """
        if interface_name == SNI_INTERFACE:
            # Activate, SecondaryActivate and Scroll are deliberate no-ops: ItemIsMenu makes the host open the menu.
            invocation.return_value(None)
            return
        menu_method_handlers: dict[str, Callable[[GLib.Variant, Gio.DBusMethodInvocation], None]] = {
            "GetLayout": self._return_layout,
            "GetGroupProperties": self._return_group_properties,
            "GetProperty": self._return_property,
            "Event": self._handle_event,
            "EventGroup": self._handle_event_group,
            "AboutToShow": self._return_about_to_show,
            "AboutToShowGroup": self._return_about_to_show_group,
        }
        handler = menu_method_handlers.get(method_name)
        if handler is None:
            invocation.return_dbus_error(UNKNOWN_METHOD_ERROR, method_name)
            return
        handler(parameters, invocation)

    def _return_layout(self, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        """Answer ``GetLayout``: the subtree under ``parentId``, cut to ``recursionDepth`` levels below it.

        A click on a submenu's item names that item's id; a host may ask for any submenu's layout by its id. An id
        that is not in the menu is refused with ``InvalidArgs``, as libdbusmenu does. ``propertyNames`` is ignored:
        every property is sent.
        """
        parent_id, recursion_depth, _property_names = parameters.unpack()
        revision, root = build_layout(self._menu, self._revision)
        parent = find_menu_node(root, parent_id)
        if parent is None:
            invocation.return_dbus_error(INVALID_ARGS_ERROR, f"no menu item has the id {parent_id}")
            return
        layout = _layout_variant_tuple(trim_layout_depth(parent, recursion_depth))
        invocation.return_value(GLib.Variant("(u(ia{sv}av))", (revision, layout)))

    def _return_group_properties(self, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        """Answer ``GetGroupProperties``: the properties of each item asked for.

        Parameters
        ----------
        parameters
            ``(ids, propertyNames)``; ``propertyNames`` is ignored: every property is sent.
        invocation
            Takes the reply.
        """
        # The ids may be at any depth; none asked means every item (the root aside).
        requested_ids = set(parameters.unpack()[0])
        group = [
            (node_id, _properties_variant_dict(properties))
            for node_id, properties, _children in menu_nodes(self._menu)
            if not requested_ids or node_id in requested_ids
        ]
        invocation.return_value(GLib.Variant("(a(ia{sv}))", (group,)))

    def _return_property(self, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        """Answer ``GetProperty``: one property of one item, "" for an item or a property the menu does not have.

        Parameters
        ----------
        parameters
            ``(id, name)``: the item and the property asked for.
        invocation
            Takes the reply.
        """
        item_id, property_name = parameters.unpack()
        properties = next((props for node_id, props, _ in menu_nodes(self._menu) if node_id == item_id), {})
        invocation.return_value(GLib.Variant("(v)", (_to_variant(properties.get(property_name, "")),)))

    def _handle_event(self, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        """Answer ``Event`` at once, then schedule the click it reports, if it is one.

        Parameters
        ----------
        parameters
            ``(id, eventId, data, timestamp)``: only a ``CLICKED_EVENT`` does anything.
        invocation
            Takes the empty reply.
        """
        item_id, event_id, _data, _timestamp = parameters.unpack()
        invocation.return_value(None)
        if event_id == CLICKED_EVENT:
            GLib.idle_add(self._dispatch_click, item_id)

    def _handle_event_group(self, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        """Answer ``EventGroup``: schedule each click it reports, then reply that no id was in error.

        Parameters
        ----------
        parameters
            ``(events)``: each ``(id, eventId, data, timestamp)``; only a ``CLICKED_EVENT`` does anything.
        invocation
            Takes the reply, an empty list of ids in error.
        """
        for item_id, event_id, _data, _timestamp in parameters.unpack()[0]:
            if event_id == CLICKED_EVENT:
                GLib.idle_add(self._dispatch_click, item_id)
        invocation.return_value(GLib.Variant("(ai)", ([],)))

    def _return_about_to_show(self, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        """Answer ``AboutToShow``: whether the host must fetch the menu again; only the root's rebuild can say so.

        Parameters
        ----------
        parameters
            ``(id)``: the item whose menu is about to be shown.
        invocation
            Takes the reply.
        """
        (item_id,) = parameters.unpack()
        is_update_needed = item_id == ROOT_MENU_ID and self._refresh_root_menu()
        invocation.return_value(GLib.Variant("(b)", (is_update_needed,)))

    def _return_about_to_show_group(self, parameters: GLib.Variant, invocation: Gio.DBusMethodInvocation) -> None:
        """Answer ``AboutToShowGroup``: the root, when it is among the ids and its rebuild changed it; no id errors.

        Parameters
        ----------
        parameters
            ``(ids)``: the items whose menus are about to be shown.
        invocation
            Takes the reply.
        """
        (item_ids,) = parameters.unpack()
        updates_needed = [ROOT_MENU_ID] if ROOT_MENU_ID in item_ids and self._refresh_root_menu() else []
        invocation.return_value(GLib.Variant("(aiai)", (updates_needed, [])))

    def _dispatch_click(self, item_id: int) -> bool:
        self._on_menu_item(item_id)
        return GLib.SOURCE_REMOVE
