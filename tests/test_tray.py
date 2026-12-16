"""The tray icon serves the menu and the Id it is given, over a private bus with a fake tray watcher."""

from __future__ import annotations

import gc
import os
import subprocess
import sys
import weakref
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from duotape.config import Settings
from duotape.package_data import ICON_IDLE
from duotape.tray_menu import ALL_LEVELS_DEPTH, ROOT_ITEM_ID, MenuItem
from duotape.tray_protocol import (
    CLICKED_EVENT,
    MENU_INTERFACE,
    MENU_OBJECT_PATH,
    RESIDENT_ITEM_ID,
    SESSION_ITEM_ID,
    SNI_BUS_NAME_PREFIX,
    SNI_INTERFACE,
    SNI_OBJECT_PATH,
    WATCHER_BUS_NAME,
    WATCHER_OBJECT_PATH,
)
from duotape.tray_resident import ResidentDependencies, TrayResident
from fakes import FakeNotifier
from private_bus import (
    PRIVATE_BUS_MAIN_LOOP_MARKS,
    PROCESS_START_TIMEOUT_S,
    READY_LINE,
    REPLY_TIMEOUT_S,
    read_line_within,
    serve_main_loop,
    stop_process,
)

pytestmark = PRIVATE_BUS_MAIN_LOOP_MARKS
# The fake watcher owns the watcher's name, prints "registered <service>" for each item that registers, answers
# "is a host registered" from its second argument ("1" or "0"), and on the stdin line "host" gains a host. An optional
# fifth argument is how many registrations it refuses first, with a D-Bus error, printing "refused <service>".
FAKE_WATCHER_SCRIPT = """
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

bus_address, watcher_name, watcher_path, has_host_argument = sys.argv[1:5]
is_host_registered = has_host_argument == "1"
registrations_to_refuse = int(sys.argv[5]) if len(sys.argv) > 5 else 0
introspection = (
    f'<node><interface name="{watcher_name}">'
    '<method name="RegisterStatusNotifierItem"><arg type="s" direction="in"/></method>'
    '<property name="IsStatusNotifierHostRegistered" type="b" access="read"/>'
    '<signal name="StatusNotifierHostRegistered"/>'
    "</interface></node>"
)
flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
connection = Gio.DBusConnection.new_for_address_sync(bus_address, flags, None, None)
interface = Gio.DBusNodeInfo.new_for_xml(introspection).interfaces[0]


def on_method_call(_connection, _sender, _path, _interface, _method, parameters, invocation):
    global registrations_to_refuse
    if registrations_to_refuse > 0:
        registrations_to_refuse -= 1
        print(f"refused {parameters.unpack()[0]}", flush=True)
        invocation.return_dbus_error("org.example.Error.NotReady", "the shell is still starting")
        return
    print(f"registered {parameters.unpack()[0]}", flush=True)
    invocation.return_value(None)


def on_get_property(_connection, _sender, _path, _interface, _property):
    return GLib.Variant("b", is_host_registered)


def on_stdin_line(stream, _condition):
    global is_host_registered
    if stream.readline().strip() == "host":
        is_host_registered = True
        connection.emit_signal(None, watcher_path, watcher_name, "StatusNotifierHostRegistered", None)
    return True


connection.register_object(watcher_path, interface, on_method_call, on_get_property, None)
connection.call_sync(
    "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
    GLib.Variant("(su)", (watcher_name, 0)), None, Gio.DBusCallFlags.NONE, -1, None,
)
GLib.io_add_watch(sys.stdin, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN, on_stdin_line)
print("ready", flush=True)
GLib.MainLoop().run()
"""
# How long a test waits to be sure that nothing more happens.
QUIET_PERIOD_S = 0.3
BUS_DAEMON_NAME = "org.freedesktop.DBus"
BUS_DAEMON_PATH = "/org/freedesktop/DBus"
FIRST_MENU = [MenuItem(1, "Not recording"), MenuItem(2, "Start recording")]
SECOND_MENU = [MenuItem(1, "Making the transcript"), MenuItem(3, "Quit")]
ICON_THEME_PATH = Path("/nonexistent/icons")
# A menu two levels deep: "Recent recordings" ▸ a meeting ▸ its two actions.
RECENT_ITEM_ID = 10
MEETING_ITEM_ID = 11
PLAY_ITEM_ID = 12
OPEN_MEETING_FOLDER_ITEM_ID = 13
UNKNOWN_ITEM_ID = 999
UNKNOWN_METHOD_ERROR = "org.freedesktop.DBus.Error.UnknownMethod"
MEETING_ACTIONS = (MenuItem(PLAY_ITEM_ID, "Play"), MenuItem(OPEN_MEETING_FOLDER_ITEM_ID, "Open folder"))
NESTED_MENU = [
    MenuItem(1, "Not recording"),
    MenuItem(
        RECENT_ITEM_ID,
        "Recent recordings",
        children=(MenuItem(MEETING_ITEM_ID, "Tue 2 Dec, 09:36", children=MEETING_ACTIONS),),
    ),
]


def start_watcher(bus_address: str, *, has_host: bool, registrations_to_refuse: int = 0) -> subprocess.Popen[str]:
    arguments = [bus_address, WATCHER_BUS_NAME, WATCHER_OBJECT_PATH, "1" if has_host else "0"]
    arguments.append(str(registrations_to_refuse))
    watcher = subprocess.Popen(
        [sys.executable, "-c", FAKE_WATCHER_SCRIPT, *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert read_line_within(watcher.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE
    return watcher


def stop_watcher(watcher: subprocess.Popen[str]) -> None:
    if watcher.stdin is not None:
        watcher.stdin.close()
    stop_process(watcher)


@pytest.fixture
def fake_watcher(private_bus_address: str) -> Iterator[subprocess.Popen[str]]:
    watcher = start_watcher(private_bus_address, has_host=True)
    yield watcher
    stop_watcher(watcher)


@pytest.fixture
def client_connection(private_bus_address: str) -> Any:
    """A connection of the test's own, apart from the tray's, to call the tray as a host would."""
    from gi.repository import Gio

    from duotape.session_bus import connect

    connection = connect(Gio, private_bus_address)
    yield connection
    connection.close_sync(None)


def call(connection: Any, bus_name: str, object_path: str, interface: str, method: str, arguments: Any = None) -> Any:
    """Call a method while serving the main loop; return the unpacked reply, or the ``GLib.Error`` it failed with."""
    from gi.repository import Gio, GLib

    outcomes: list[Any] = []

    def on_reply(source: Any, task: Any) -> None:
        try:
            outcomes.append(source.call_finish(task).unpack())
        except GLib.Error as err:
            outcomes.append(err)

    connection.call(
        bus_name, object_path, interface, method, arguments, None, Gio.DBusCallFlags.NONE, REPLY_TIMEOUT_S * 1000,
        None, on_reply,
    )  # fmt: skip
    serve_main_loop(until=lambda: bool(outcomes))
    assert outcomes, f"no reply to {method}"
    return outcomes[0]


def get_item_id(connection: Any, owner: str) -> Any:
    from gi.repository import GLib

    arguments = GLib.Variant("(ss)", (SNI_INTERFACE, "Id"))
    reply = call(connection, owner, SNI_OBJECT_PATH, "org.freedesktop.DBus.Properties", "Get", arguments)
    return reply[0]


def served_children(connection: Any, owner: str) -> list[tuple[int, str]]:
    from gi.repository import GLib

    arguments = GLib.Variant("(iias)", (0, -1, []))
    _revision, (_root_id, _root_properties, children) = call(
        connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "GetLayout", arguments
    )
    return [(item_id, properties["label"]) for item_id, properties, _grandchildren in children]


def make_tray(
    bus_address: str,
    item_id: str,
    on_menu_item: Callable[[int], None] = lambda _item: None,
    on_host_lost: Callable[[], None] | None = None,
    on_host_returned: Callable[[], None] | None = None,
    register_retry_interval_s: float | None = None,
    **extra_keywords: Any,
) -> Any:
    from duotape.tray import TrayIcon

    retry_keywords = (
        {} if register_retry_interval_s is None else {"register_retry_interval_s": register_retry_interval_s}
    )
    return TrayIcon(
        ICON_THEME_PATH,
        item_id=item_id,
        on_menu_item=on_menu_item,
        on_host_lost=on_host_lost,
        on_host_returned=on_host_returned,
        bus_address=bus_address,
        **retry_keywords,
        **extra_keywords,
    )


def has_owner(connection: Any, bus_name: str) -> bool:
    from gi.repository import GLib

    reply = call(connection, BUS_DAEMON_NAME, BUS_DAEMON_PATH, BUS_DAEMON_NAME, "NameHasOwner",
                 GLib.Variant("(s)", (bus_name,)))  # fmt: skip
    return reply[0]


def test_the_icon_registers_under_a_numbered_name(
    private_bus_address: str, fake_watcher: subprocess.Popen[str]
) -> None:
    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-recording", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        expected_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-1"
        assert read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {expected_name}"
    finally:
        tray.hide()


def test_the_item_id_is_the_one_given(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        assert get_item_id(client_connection, owner) == RESIDENT_ITEM_ID
    finally:
        tray.hide()


def test_the_menu_served_is_the_one_given(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        assert served_children(client_connection, owner) == [(1, "Not recording"), (2, "Start recording")]
        tray.set_state("duotape-working", "duotape", SECOND_MENU)
        assert served_children(client_connection, owner) == [(1, "Making the transcript"), (3, "Quit")]
    finally:
        tray.hide()


def test_layout_updated_only_when_the_menu_changes(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import Gio

    layout_updates: list[int] = []
    client_connection.signal_subscribe(
        None, MENU_INTERFACE, "LayoutUpdated", MENU_OBJECT_PATH, None, Gio.DBusSignalFlags.NONE,
        lambda _connection, _sender, _path, _interface, _signal, parameters: layout_updates.append(
            parameters.unpack()[0]
        ),
    )  # fmt: skip
    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        tray.set_state("duotape-idle", "duotape", list(FIRST_MENU))
        serve_main_loop(until=lambda: bool(layout_updates), timeout_s=QUIET_PERIOD_S)
        assert layout_updates == []
        tray.set_state("duotape-working", "duotape", SECOND_MENU)
        serve_main_loop(until=lambda: bool(layout_updates))
        tray.set_state("duotape-working", "duotape", list(SECOND_MENU))
        serve_main_loop(until=lambda: len(layout_updates) > 1, timeout_s=QUIET_PERIOD_S)
        assert len(layout_updates) == 1
    finally:
        tray.hide()


def test_clicks_on_the_icon_itself_do_nothing(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import GLib

    clicked_items: list[int] = []
    tray = make_tray(private_bus_address, SESSION_ITEM_ID, on_menu_item=clicked_items.append)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        position = GLib.Variant("(ii)", (0, 0))
        for method, arguments in (
            ("Activate", position),
            ("SecondaryActivate", position),
            ("Scroll", GLib.Variant("(is)", (1, "vertical"))),
        ):
            call(client_connection, owner, SNI_OBJECT_PATH, SNI_INTERFACE, method, arguments)
        serve_main_loop(until=lambda: bool(clicked_items), timeout_s=QUIET_PERIOD_S)
        assert clicked_items == []
    finally:
        tray.hide()


def test_hide_releases_the_name_and_the_objects(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import GLib

    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    assert tray.show() is True
    bus_name = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
    owner = call(client_connection, BUS_DAEMON_NAME, BUS_DAEMON_PATH, BUS_DAEMON_NAME, "GetNameOwner",
                 GLib.Variant("(s)", (bus_name,)))[0]  # fmt: skip
    assert has_owner(client_connection, bus_name) is True
    tray.hide()
    serve_main_loop(until=lambda: not has_owner(client_connection, bus_name))
    assert has_owner(client_connection, bus_name) is False
    reply = call(
        client_connection, owner, SNI_OBJECT_PATH, "org.freedesktop.DBus.Properties", "Get",
        GLib.Variant("(ss)", (SNI_INTERFACE, "Id")),
    )  # fmt: skip
    assert isinstance(reply, GLib.Error)


def test_a_vanished_watcher_takes_the_icon_off_the_bus(private_bus_address: str, client_connection: Any) -> None:
    from gi.repository import GLib

    watcher = start_watcher(private_bus_address, has_host=True)
    host_lost_calls: list[str] = []
    tray = make_tray(private_bus_address, SESSION_ITEM_ID, on_host_lost=lambda: host_lost_calls.append("lost"))
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        bus_name = read_line_within(watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        owner = call(client_connection, BUS_DAEMON_NAME, BUS_DAEMON_PATH, BUS_DAEMON_NAME, "GetNameOwner",
                     GLib.Variant("(s)", (bus_name,)))[0]  # fmt: skip
        stop_watcher(watcher)
        serve_main_loop(until=lambda: bool(host_lost_calls))
        assert host_lost_calls == ["lost"]
        serve_main_loop(until=lambda: not has_owner(client_connection, bus_name))
        assert has_owner(client_connection, bus_name) is False
        reply = call(
            client_connection, owner, SNI_OBJECT_PATH, "org.freedesktop.DBus.Properties", "Get",
            GLib.Variant("(ss)", (SNI_INTERFACE, "Id")),
        )  # fmt: skip
        assert isinstance(reply, GLib.Error)
    finally:
        tray.hide()
        stop_watcher(watcher)


def test_a_returning_watcher_gets_the_icon_under_a_fresh_name(private_bus_address: str) -> None:
    watcher = start_watcher(private_bus_address, has_host=True)
    events: list[str] = []
    tray = make_tray(
        private_bus_address,
        SESSION_ITEM_ID,
        on_host_lost=lambda: events.append("lost"),
        on_host_returned=lambda: events.append("returned"),
    )
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    returned_watcher = None
    try:
        assert tray.show() is True
        stop_watcher(watcher)
        serve_main_loop(until=lambda: events == ["lost"])
        assert events == ["lost"]
        returned_watcher = start_watcher(private_bus_address, has_host=True)
        serve_main_loop(until=lambda: "returned" in events)
        assert events == ["lost", "returned"]
        expected_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-2"
        assert read_line_within(returned_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {expected_name}"
    finally:
        tray.hide()
        stop_watcher(watcher)
        if returned_watcher is not None:
            stop_watcher(returned_watcher)


def test_a_host_registered_later_brings_the_icon(private_bus_address: str) -> None:
    watcher = start_watcher(private_bus_address, has_host=False)
    returned_calls: list[str] = []
    tray = make_tray(private_bus_address, SESSION_ITEM_ID, on_host_returned=lambda: returned_calls.append("back"))
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is False
        first_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-1"
        assert read_line_within(watcher.stdout, REPLY_TIMEOUT_S) == f"registered {first_name}"
        serve_main_loop(until=lambda: bool(returned_calls), timeout_s=QUIET_PERIOD_S)
        assert returned_calls == []
        # The watcher that is already there registers nothing more until a host arrives.
        assert read_line_within(watcher.stdout, QUIET_PERIOD_S) == ""
        assert watcher.stdin is not None
        watcher.stdin.write("host\n")
        watcher.stdin.flush()
        serve_main_loop(until=lambda: bool(returned_calls))
        assert returned_calls == ["back"]
        second_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-2"
        assert read_line_within(watcher.stdout, REPLY_TIMEOUT_S) == f"registered {second_name}"
    finally:
        tray.hide()
        stop_watcher(watcher)


def test_hide_stops_watching_for_the_tray(private_bus_address: str) -> None:
    watcher = start_watcher(private_bus_address, has_host=True)
    events: list[str] = []
    tray = make_tray(private_bus_address, SESSION_ITEM_ID, on_host_lost=lambda: events.append("lost"),
                     on_host_returned=lambda: events.append("returned"))  # fmt: skip
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    returned_watcher = None
    try:
        assert tray.show() is True
        tray.hide()
        tray.hide()  # hiding twice is harmless
        stop_watcher(watcher)
        returned_watcher = start_watcher(private_bus_address, has_host=True)
        serve_main_loop(until=lambda: bool(events), timeout_s=QUIET_PERIOD_S)
        assert events == []
        assert read_line_within(returned_watcher.stdout, QUIET_PERIOD_S) == ""
    finally:
        tray.hide()
        stop_watcher(watcher)
        if returned_watcher is not None:
            stop_watcher(returned_watcher)


def test_hide_lets_go_of_the_watching_callbacks(private_bus_address: str, fake_watcher: subprocess.Popen[str]) -> None:
    """The bus holds the tray's callbacks until the name watch and the signal subscription are dropped."""
    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    assert tray.show() is True
    serve_main_loop(until=lambda: False, timeout_s=QUIET_PERIOD_S)
    tray.hide()
    serve_main_loop(until=lambda: False, timeout_s=QUIET_PERIOD_S)
    tray_reference = weakref.ref(tray)
    del tray
    gc.collect()
    assert tray_reference() is None


def test_a_host_registering_on_the_watcher_that_shows_the_icon_changes_nothing(
    private_bus_address: str, fake_watcher: subprocess.Popen[str]
) -> None:
    returned_calls: list[str] = []
    tray = make_tray(private_bus_address, SESSION_ITEM_ID, on_host_returned=lambda: returned_calls.append("back"))
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        first_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-1"
        assert read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {first_name}"
        assert fake_watcher.stdin is not None
        fake_watcher.stdin.write("host\n")
        fake_watcher.stdin.flush()
        serve_main_loop(until=lambda: bool(returned_calls), timeout_s=QUIET_PERIOD_S)
        assert returned_calls == []
        assert read_line_within(fake_watcher.stdout, QUIET_PERIOD_S) == ""
    finally:
        tray.hide()


def test_a_watcher_that_appears_after_show_found_none_brings_the_icon(private_bus_address: str) -> None:
    events: list[str] = []
    tray = make_tray(private_bus_address, SESSION_ITEM_ID, on_host_lost=lambda: events.append("lost"),
                     on_host_returned=lambda: events.append("returned"))  # fmt: skip
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    watcher = None
    try:
        assert tray.show() is False
        serve_main_loop(until=lambda: bool(events), timeout_s=QUIET_PERIOD_S)
        assert events == []  # no watcher is not a watcher lost
        watcher = start_watcher(private_bus_address, has_host=True)
        serve_main_loop(until=lambda: bool(events))
        assert events == ["returned"]
        expected_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-2"
        assert read_line_within(watcher.stdout, REPLY_TIMEOUT_S) == f"registered {expected_name}"
    finally:
        tray.hide()
        if watcher is not None:
            stop_watcher(watcher)


# A watcher that is asked whether a host is registered answers no, and gains a host right after the answer.
RACE_WATCHER_SCRIPT = FAKE_WATCHER_SCRIPT.replace(
    "def on_get_property(_connection, _sender, _path, _interface, _property):\n"
    '    return GLib.Variant("b", is_host_registered)',
    """def gain_host():
    global is_host_registered
    is_host_registered = True
    connection.emit_signal(None, watcher_path, watcher_name, "StatusNotifierHostRegistered", None)
    return False


def on_get_property(_connection, _sender, _path, _interface, _property):
    answer = is_host_registered
    if not answer:
        GLib.idle_add(gain_host)
    return GLib.Variant("b", answer)""",
)


def test_a_host_registering_just_after_the_first_check_brings_the_icon(private_bus_address: str) -> None:
    assert "gain_host" in RACE_WATCHER_SCRIPT
    arguments = [private_bus_address, WATCHER_BUS_NAME, WATCHER_OBJECT_PATH, "0"]
    watcher = subprocess.Popen(
        [sys.executable, "-c", RACE_WATCHER_SCRIPT, *arguments],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert read_line_within(watcher.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE
    returned_calls: list[str] = []
    tray = make_tray(private_bus_address, SESSION_ITEM_ID, on_host_returned=lambda: returned_calls.append("back"))
    try:
        assert tray.show() is False
        serve_main_loop(until=lambda: bool(returned_calls))
        assert returned_calls == ["back"]
    finally:
        tray.hide()
        stop_watcher(watcher)


# A short retry interval, so the tests do not wait for the production one.
TEST_RETRY_INTERVAL_S = 0.1


def read_lines_until(watcher: subprocess.Popen[str], last_line_prefix: str) -> list[str]:
    """Read the fake watcher's lines up to and including the first that starts with ``last_line_prefix``.

    The lines are already written when this is called, so reading blocks only briefly (and never when they are
    buffered, which a timed read would miss).
    """
    assert watcher.stdout is not None
    lines: list[str] = []
    while not lines or not lines[-1].startswith(last_line_prefix):
        line = watcher.stdout.readline().strip()
        assert line, f"no line starting with {last_line_prefix!r}; got {lines}"
        lines.append(line)
    return lines


def test_a_registration_the_watcher_refuses_is_retried_until_it_takes_the_icon(private_bus_address: str) -> None:
    # GNOME's watcher may hold its reply until the shell has started: nothing else would bring the icon then.
    watcher = start_watcher(private_bus_address, has_host=True, registrations_to_refuse=2)
    returned_calls: list[str] = []
    tray = make_tray(
        private_bus_address,
        SESSION_ITEM_ID,
        on_host_returned=lambda: returned_calls.append("back"),
        register_retry_interval_s=TEST_RETRY_INTERVAL_S,
    )
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is False
        serve_main_loop(until=lambda: bool(returned_calls))
        assert returned_calls == ["back"]
        lines = read_lines_until(watcher, "registered")
        assert [line.split()[0] for line in lines] == ["refused", "refused", "registered"]
        registered_number = int(lines[-1].rsplit("-", 1)[1])
        assert registered_number == len(lines)  # each attempt took the next numbered name
        assert read_line_within(watcher.stdout, QUIET_PERIOD_S) == ""  # and the icon is exported once
    finally:
        tray.hide()
        stop_watcher(watcher)


def test_hide_cancels_a_pending_registration_retry(private_bus_address: str) -> None:
    watcher = start_watcher(private_bus_address, has_host=True, registrations_to_refuse=1)
    returned_calls: list[str] = []
    tray = make_tray(
        private_bus_address,
        SESSION_ITEM_ID,
        on_host_returned=lambda: returned_calls.append("back"),
        register_retry_interval_s=TEST_RETRY_INTERVAL_S,
    )
    try:
        assert tray.show() is False
        assert read_line_within(watcher.stdout, REPLY_TIMEOUT_S).startswith("refused")
        tray.hide()
        serve_main_loop(until=lambda: bool(returned_calls), timeout_s=TEST_RETRY_INTERVAL_S * 5)
        assert returned_calls == []
        assert read_line_within(watcher.stdout, QUIET_PERIOD_S) == ""
    finally:
        tray.hide()
        stop_watcher(watcher)


def test_a_hide_while_a_show_waits_for_a_host_leaves_the_icon_hidden(private_bus_address: str) -> None:
    # The resident hides and shows one icon at every hand-over: a show that did not find a host must not come back
    # on its own after the hide.
    watcher = start_watcher(private_bus_address, has_host=False)
    returned_calls: list[str] = []
    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID, on_host_returned=lambda: returned_calls.append("back"))
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is False
        assert read_line_within(watcher.stdout, REPLY_TIMEOUT_S).startswith("registered")
        tray.hide()
        assert watcher.stdin is not None
        watcher.stdin.write("host\n")
        watcher.stdin.flush()
        serve_main_loop(until=lambda: bool(returned_calls), timeout_s=QUIET_PERIOD_S * 3)
        assert returned_calls == []
        assert read_line_within(watcher.stdout, QUIET_PERIOD_S) == ""
    finally:
        tray.hide()
        stop_watcher(watcher)


def test_a_hide_while_no_watcher_is_there_leaves_the_icon_hidden(private_bus_address: str) -> None:
    returned_calls: list[str] = []
    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID, on_host_returned=lambda: returned_calls.append("back"))
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    watcher = None
    try:
        assert tray.show() is False
        tray.hide()
        watcher = start_watcher(private_bus_address, has_host=True)
        serve_main_loop(until=lambda: bool(returned_calls), timeout_s=QUIET_PERIOD_S * 3)
        assert returned_calls == []
        assert read_line_within(watcher.stdout, QUIET_PERIOD_S) == ""
    finally:
        tray.hide()
        if watcher is not None:
            stop_watcher(watcher)


def test_the_first_export_takes_the_number_given(private_bus_address: str, fake_watcher: subprocess.Popen[str]) -> None:
    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID, first_export_number=4)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        expected_name = f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-4"
        assert read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {expected_name}"
        assert tray.next_export_number == 5
    finally:
        tray.hide()


def about_to_show(connection: Any, owner: str, item_id: int) -> bool:
    from gi.repository import GLib

    return call(connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "AboutToShow", GLib.Variant("(i)", (item_id,)))[0]


def test_about_to_show_rebuilds_a_changed_menu(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import Gio

    layout_updates: list[int] = []
    client_connection.signal_subscribe(
        None, MENU_INTERFACE, "LayoutUpdated", MENU_OBJECT_PATH, None, Gio.DBusSignalFlags.NONE,
        lambda _connection, _sender, _path, _interface, _signal, parameters: layout_updates.append(
            parameters.unpack()[0]
        ),
    )  # fmt: skip
    current_menu = [FIRST_MENU]
    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID, refresh_menu=lambda: current_menu[0])
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        assert about_to_show(client_connection, owner, 0) is False
        serve_main_loop(until=lambda: bool(layout_updates), timeout_s=QUIET_PERIOD_S)
        assert layout_updates == []
        current_menu[0] = SECOND_MENU
        assert about_to_show(client_connection, owner, 0) is True
        serve_main_loop(until=lambda: bool(layout_updates))
        assert layout_updates == [2]
        assert served_children(client_connection, owner) == [(1, "Making the transcript"), (3, "Quit")]
        assert about_to_show(client_connection, owner, 0) is False
        current_menu[0] = FIRST_MENU
        layout_updates.clear()
        assert about_to_show(client_connection, owner, 3) is False  # only the root asks for a rebuild
        serve_main_loop(until=lambda: bool(layout_updates), timeout_s=QUIET_PERIOD_S)
        assert layout_updates == []
        assert served_children(client_connection, owner) == [(1, "Making the transcript"), (3, "Quit")]
    finally:
        tray.hide()


def test_about_to_show_group_lists_the_root_when_its_menu_changed(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import GLib

    current_menu = [FIRST_MENU]
    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID, refresh_menu=lambda: current_menu[0])
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        arguments = GLib.Variant("(ai)", ([0, 3],))
        args = (client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "AboutToShowGroup", arguments)
        assert call(*args) == ([], [])
        current_menu[0] = SECOND_MENU
        assert call(*args) == ([0], [])
        assert call(*args) == ([], [])
        current_menu[0] = FIRST_MENU
        other_ids = GLib.Variant("(ai)", ([3],))
        assert call(client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "AboutToShowGroup", other_ids) == (
            [],
            [],
        )
        assert served_children(client_connection, owner) == [(1, "Making the transcript"), (3, "Quit")]
    finally:
        tray.hide()


def test_about_to_show_without_a_refresh_answers_false(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        assert about_to_show(client_connection, owner, 0) is False
    finally:
        tray.hide()


def test_about_to_show_answers_false_when_the_menu_cannot_be_read(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    # A refresh that raises must not leave the host's call unanswered (it would wait for its timeout).
    def unreadable_menu() -> list[MenuItem]:
        raise OSError("OBS's config is unreadable")

    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID, refresh_menu=unreadable_menu)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        assert about_to_show(client_connection, owner, 0) is False
        assert served_children(client_connection, owner) == [(1, "Not recording"), (2, "Start recording")]
    finally:
        tray.hide()


def get_layout(connection: Any, owner: str, parent_id: int, recursion_depth: int) -> Any:
    """Return GetLayout's reply for ``parent_id``, ``recursion_depth`` levels deep, or the ``GLib.Error`` it gave."""
    from gi.repository import GLib

    arguments = GLib.Variant("(iias)", (parent_id, recursion_depth, []))
    return call(connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "GetLayout", arguments)


def node_ids_by_level(node: Any) -> list[list[int]]:
    """Return the ids of a layout's nodes, one list per level, the given node's own level first."""
    levels: list[list[int]] = []
    current_level = [node]
    while current_level:
        levels.append([each[0] for each in current_level])
        current_level = [child for each in current_level for child in each[2]]
    return levels


def show_nested_menu(bus_address: str, watcher: subprocess.Popen[str], **tray_keywords: Any) -> tuple[Any, str]:
    """Show a tray serving ``NESTED_MENU``; return the tray and its bus name."""
    tray = make_tray(bus_address, RESIDENT_ITEM_ID, **tray_keywords)
    tray.set_state("duotape-idle", "duotape", NESTED_MENU)
    assert tray.show() is True
    owner = read_line_within(watcher.stdout, REPLY_TIMEOUT_S).split()[1]
    return tray, owner


def test_a_nested_menu_is_served_whole(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    tray, owner = show_nested_menu(private_bus_address, fake_watcher)
    try:
        _revision, root = get_layout(client_connection, owner, ROOT_ITEM_ID, ALL_LEVELS_DEPTH)
        assert node_ids_by_level(root) == [
            [ROOT_ITEM_ID],
            [1, RECENT_ITEM_ID],
            [MEETING_ITEM_ID],
            [PLAY_ITEM_ID, OPEN_MEETING_FOLDER_ITEM_ID],
        ]
        recent = root[2][1]
        assert recent[1]["children-display"] == "submenu"
        meeting = recent[2][0]
        assert meeting[1]["label"] == "Tue 2 Dec, 09:36"
        assert [action[1]["label"] for action in meeting[2]] == ["Play", "Open folder"]
    finally:
        tray.hide()


def test_get_layout_of_a_submenu_returns_its_children(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    tray, owner = show_nested_menu(private_bus_address, fake_watcher)
    try:
        _revision, recent = get_layout(client_connection, owner, RECENT_ITEM_ID, ALL_LEVELS_DEPTH)
        assert node_ids_by_level(recent) == [
            [RECENT_ITEM_ID],
            [MEETING_ITEM_ID],
            [PLAY_ITEM_ID, OPEN_MEETING_FOLDER_ITEM_ID],
        ]
        _revision, meeting = get_layout(client_connection, owner, MEETING_ITEM_ID, ALL_LEVELS_DEPTH)
        assert node_ids_by_level(meeting) == [[MEETING_ITEM_ID], [PLAY_ITEM_ID, OPEN_MEETING_FOLDER_ITEM_ID]]
    finally:
        tray.hide()


def test_get_layout_of_an_unknown_item_is_refused(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import Gio, GLib

    tray, owner = show_nested_menu(private_bus_address, fake_watcher)
    try:
        reply = get_layout(client_connection, owner, UNKNOWN_ITEM_ID, ALL_LEVELS_DEPTH)
        assert isinstance(reply, GLib.Error)
        assert Gio.DBusError.get_remote_error(reply) == "org.freedesktop.DBus.Error.InvalidArgs"
    finally:
        tray.hide()


def test_get_layout_honors_the_recursion_depth(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    tray, owner = show_nested_menu(private_bus_address, fake_watcher)
    try:
        _revision, root_alone = get_layout(client_connection, owner, 0, 0)
        assert node_ids_by_level(root_alone) == [[0]]
        _revision, one_level = get_layout(client_connection, owner, 0, 1)
        assert node_ids_by_level(one_level) == [[0], [1, RECENT_ITEM_ID]]
        assert one_level[2][1][1]["children-display"] == "submenu"  # a cut submenu still says it has children
        _revision, two_levels = get_layout(client_connection, owner, RECENT_ITEM_ID, 1)
        assert node_ids_by_level(two_levels) == [[RECENT_ITEM_ID], [MEETING_ITEM_ID]]
    finally:
        tray.hide()


def test_group_properties_include_nested_items(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import GLib

    tray, owner = show_nested_menu(private_bus_address, fake_watcher)
    try:
        requested = GLib.Variant("(aias)", ([PLAY_ITEM_ID, OPEN_MEETING_FOLDER_ITEM_ID], []))
        (group,) = call(client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "GetGroupProperties", requested)
        assert {item_id: properties["label"] for item_id, properties in group} == {
            PLAY_ITEM_ID: "Play",
            OPEN_MEETING_FOLDER_ITEM_ID: "Open folder",
        }
        every_item = GLib.Variant("(aias)", ([], []))
        (whole_group,) = call(
            client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "GetGroupProperties", every_item
        )
        assert [item_id for item_id, _properties in whole_group] == [
            1,
            RECENT_ITEM_ID,
            MEETING_ITEM_ID,
            PLAY_ITEM_ID,
            OPEN_MEETING_FOLDER_ITEM_ID,
        ]
        label_of_play = GLib.Variant("(is)", (PLAY_ITEM_ID, "label"))
        (label,) = call(client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "GetProperty", label_of_play)
        assert label == "Play"
    finally:
        tray.hide()


def test_a_change_inside_a_submenu_tells_the_host_to_fetch_each_submenu_again(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    # KDE Plasma fetches only the parent a LayoutUpdated names, and never fetches an opened submenu again on its own.
    from gi.repository import Gio

    updated_parents: list[tuple[int, int]] = []
    client_connection.signal_subscribe(
        None, MENU_INTERFACE, "LayoutUpdated", MENU_OBJECT_PATH, None, Gio.DBusSignalFlags.NONE,
        lambda _connection, _sender, _path, _interface, _signal, parameters: updated_parents.append(
            parameters.unpack()
        ),
    )  # fmt: skip
    tray, _owner = show_nested_menu(private_bus_address, fake_watcher)
    expected_parents = [ROOT_ITEM_ID, RECENT_ITEM_ID, MEETING_ITEM_ID]
    try:
        with_a_transcript = (*MEETING_ACTIONS, MenuItem(14, "Open the transcript"))
        meeting = MenuItem(MEETING_ITEM_ID, "Tue 2 Dec, 09:36", children=with_a_transcript)
        changed_menu = [NESTED_MENU[0], MenuItem(RECENT_ITEM_ID, "Recent recordings", children=(meeting,))]
        tray.set_state("duotape-idle", "duotape", changed_menu)
        serve_main_loop(until=lambda: len(updated_parents) >= len(expected_parents))
        serve_main_loop(until=lambda: len(updated_parents) > len(expected_parents), timeout_s=QUIET_PERIOD_S)
        assert sorted(parent for _revision, parent in updated_parents) == sorted(expected_parents)
        assert len({revision for revision, _parent in updated_parents}) == 1
    finally:
        tray.hide()


def test_a_submenu_new_to_the_menu_is_not_named_in_a_layout_update(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    # A host has no submenu yet for an id it has not seen; the root's update brings it.
    from gi.repository import Gio

    updated_parents: list[int] = []
    client_connection.signal_subscribe(
        None, MENU_INTERFACE, "LayoutUpdated", MENU_OBJECT_PATH, None, Gio.DBusSignalFlags.NONE,
        lambda _connection, _sender, _path, _interface, _signal, parameters: updated_parents.append(
            parameters.unpack()[1]
        ),
    )  # fmt: skip
    tray = make_tray(private_bus_address, RESIDENT_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    try:
        assert tray.show() is True
        tray.set_state("duotape-idle", "duotape", NESTED_MENU)
        serve_main_loop(until=lambda: bool(updated_parents))
        serve_main_loop(until=lambda: len(updated_parents) > 1, timeout_s=QUIET_PERIOD_S)
        assert updated_parents == [ROOT_ITEM_ID]
    finally:
        tray.hide()


def test_a_click_on_a_nested_item_reaches_the_callback(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import GLib

    clicked_items: list[int] = []
    tray, owner = show_nested_menu(private_bus_address, fake_watcher, on_menu_item=clicked_items.append)
    try:
        click = GLib.Variant("(isvu)", (PLAY_ITEM_ID, CLICKED_EVENT, GLib.Variant("i", 0), 0))
        call(client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "Event", click)
        serve_main_loop(until=lambda: bool(clicked_items))
        assert clicked_items == [PLAY_ITEM_ID]
    finally:
        tray.hide()


def get_icon_name(connection: Any, owner: str) -> str:
    from gi.repository import GLib

    arguments = GLib.Variant("(ss)", (SNI_INTERFACE, "IconName"))
    reply = call(connection, owner, SNI_OBJECT_PATH, "org.freedesktop.DBus.Properties", "Get", arguments)
    return reply[0]


def test_a_resident_whose_obs_check_raises_shows_the_idle_icon_on_the_bus(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any, tmp_path: Path
) -> None:
    # The scene collection has another shape: the OBS check raises. The icon a host sees must be the idle one, with a
    # menu, and never the recording look the tray icon starts with.
    from gi.repository import GLib

    def raise_for_an_odd_collection(_settings: Settings) -> bool:
        raise AttributeError("'list' object has no attribute 'get'")

    trays: list[Any] = []

    def make_resident_tray(on_menu_item, on_host_lost, on_host_returned, refresh_menu) -> Any:
        tray = make_tray(
            private_bus_address, RESIDENT_ITEM_ID, on_menu_item, on_host_lost, on_host_returned,
            refresh_menu=refresh_menu,
        )  # fmt: skip
        trays.append(tray)
        return tray

    resident = TrayResident(
        ResidentDependencies(
            load_settings=lambda: Settings(recordings_dir=tmp_path / "recordings", default_mode="video"),
            read_status=lambda: None,
            is_obs_set_up=raise_for_an_odd_collection,
            make_tray=make_resident_tray,
            notifier=FakeNotifier([], can_show_buttons=False),
            start_recording=lambda _mode: None,
            open_folder=lambda _folder: None,
            open_file=lambda _file: None,
            make_private_folder=lambda _folder: None,
            read_transcriptions=lambda: [],
            installation_fingerprint=lambda: (1, 1),
            re_execute=lambda: None,
            quit=lambda _exit_code: None,
            call_later=lambda _delay_s, _callback: None,
            start_catch_up=lambda: None,
        )
    )
    try:
        resident.start("active")  # hidden while a session runs
        resident.on_session_state("inactive")  # the session ended: show
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        assert get_icon_name(client_connection, owner) == ICON_IDLE
        layout_arguments = GLib.Variant("(iias)", (0, -1, []))
        _revision, (_root_id, _root_properties, children) = call(
            client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "GetLayout", layout_arguments
        )
        labels = [properties.get("label", "") for _item_id, properties, _grandchildren in children]
        assert "Start recording (audio only)" in labels
        assert "Start recording (video + audio)" not in labels
    finally:
        for tray in trays:
            tray.hide()


def call_for_the_reply(
    connection: Any, owner: str, object_path: str, interface: str, method: str, arguments: Any
) -> Any:
    """Call a method while serving the main loop; return its reply as the tuple variant itself, not unpacked."""
    from gi.repository import Gio

    replies: list[Any] = []
    connection.call(
        owner, object_path, interface, method, arguments, None, Gio.DBusCallFlags.NONE, REPLY_TIMEOUT_S * 1000,
        None, lambda source, task: replies.append(source.call_finish(task)),
    )  # fmt: skip
    serve_main_loop(until=lambda: bool(replies))
    assert replies, f"no reply to {method}"
    return replies[0]


def test_each_menu_method_replies_with_its_signature_and_value(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import GLib

    tray, owner = show_nested_menu(private_bus_address, fake_watcher)
    click = GLib.Variant("(isvu)", (PLAY_ITEM_ID, CLICKED_EVENT, GLib.Variant("i", 0), 0))
    hover = (PLAY_ITEM_ID, "hovered", GLib.Variant("i", 0), 0)
    first_revision = 1
    play_properties = {"label": "Play", "enabled": True, "visible": True}
    calls_and_replies = [
        ("GetGroupProperties", GLib.Variant("(aias)", ([PLAY_ITEM_ID], [])), "(a(ia{sv}))",
         ([(PLAY_ITEM_ID, play_properties)],)),
        ("GetProperty", GLib.Variant("(is)", (PLAY_ITEM_ID, "label")), "(v)", ("Play",)),
        ("GetProperty", GLib.Variant("(is)", (PLAY_ITEM_ID, "no-such-property")), "(v)", ("",)),
        ("GetProperty", GLib.Variant("(is)", (UNKNOWN_ITEM_ID, "label")), "(v)", ("",)),
        ("Event", click, "()", ()),
        ("EventGroup", GLib.Variant("(a(isvu))", ([hover],)), "(ai)", ([],)),
        ("AboutToShow", GLib.Variant("(i)", (ROOT_ITEM_ID,)), "(b)", (False,)),
        ("AboutToShowGroup", GLib.Variant("(ai)", ([ROOT_ITEM_ID],)), "(aiai)", ([], [])),
    ]  # fmt: skip
    try:
        layout_reply = call_for_the_reply(
            client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "GetLayout",
            GLib.Variant("(iias)", (MEETING_ITEM_ID, ALL_LEVELS_DEPTH, [])),
        )  # fmt: skip
        assert layout_reply.get_type_string() == "(u(ia{sv}av))"
        revision, (meeting_id, _meeting_properties, actions) = layout_reply.unpack()
        assert (revision, meeting_id) == (first_revision, MEETING_ITEM_ID)
        assert [(action_id, properties) for action_id, properties, _children in actions] == [
            (PLAY_ITEM_ID, play_properties),
            (OPEN_MEETING_FOLDER_ITEM_ID, {"label": "Open folder", "enabled": True, "visible": True}),
        ]
        for method, arguments, signature, value in calls_and_replies:
            reply = call_for_the_reply(client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, method, arguments)
            assert (method, reply.get_type_string(), reply.unpack()) == (method, signature, value)
    finally:
        tray.hide()


def test_each_item_method_replies_empty(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    from gi.repository import GLib

    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    position = GLib.Variant("(ii)", (0, 0))
    try:
        assert tray.show() is True
        owner = read_line_within(fake_watcher.stdout, REPLY_TIMEOUT_S).split()[1]
        for method, arguments in (
            ("Activate", position),
            ("SecondaryActivate", position),
            ("ContextMenu", position),
            ("Scroll", GLib.Variant("(is)", (1, "vertical"))),
        ):
            reply = call_for_the_reply(client_connection, owner, SNI_OBJECT_PATH, SNI_INTERFACE, method, arguments)
            assert (method, reply.get_type_string()) == (method, "()")
    finally:
        tray.hide()


def test_an_unknown_menu_method_is_refused_on_the_bus(
    private_bus_address: str, fake_watcher: subprocess.Popen[str], client_connection: Any
) -> None:
    # GDBus refuses a method the introspection does not declare before the tray's handler is called.
    from gi.repository import Gio, GLib

    tray, owner = show_nested_menu(private_bus_address, fake_watcher)
    try:
        reply = call(client_connection, owner, MENU_OBJECT_PATH, MENU_INTERFACE, "Frobnicate", None)
        assert isinstance(reply, GLib.Error)
        assert Gio.DBusError.get_remote_error(reply) == UNKNOWN_METHOD_ERROR
    finally:
        tray.hide()


class RecordingInvocation:
    """Stands in for a ``Gio.DBusMethodInvocation``: notes each reply in ``steps``, with its signature and value."""

    def __init__(self, steps: list[tuple[Any, ...]]) -> None:
        self.steps = steps

    def return_value(self, value: Any) -> None:
        self.steps.append(("reply", None if value is None else (value.get_type_string(), value.unpack())))

    def return_dbus_error(self, error_name: str, message: str) -> None:
        self.steps.append(("error", error_name, message))


def handle_method_call(
    tray: Any, interface: str, method: str, arguments: Any, steps: list[tuple[Any, ...]] | None = None
) -> list[tuple[Any, ...]]:
    """Call the tray's method handler as GDBus would; return ``steps`` (a new list if None) with its replies added."""
    from gi.repository import GLib

    steps = [] if steps is None else steps
    object_path = SNI_OBJECT_PATH if interface == SNI_INTERFACE else MENU_OBJECT_PATH
    parameters = arguments if arguments is not None else GLib.Variant("()", ())
    tray._handle_method_call(None, ":1.1", object_path, interface, method, parameters, RecordingInvocation(steps))
    return steps


def test_a_method_no_handler_knows_is_answered_by_its_interface(private_bus_address: str) -> None:
    # GDBus refuses an undeclared method itself (see above), so the handler's own answer is read by calling it.
    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", FIRST_MENU)
    assert handle_method_call(tray, MENU_INTERFACE, "Frobnicate", None) == [
        ("error", UNKNOWN_METHOD_ERROR, "Frobnicate")
    ]
    # Every method of the item's interface is answered empty, a menu method's name included.
    assert handle_method_call(tray, SNI_INTERFACE, "Frobnicate", None) == [("reply", None)]
    assert handle_method_call(tray, SNI_INTERFACE, "GetLayout", None) == [("reply", None)]


def test_event_replies_before_its_click_is_scheduled_and_event_group_after(
    private_bus_address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gi.repository import GLib

    tray = make_tray(private_bus_address, SESSION_ITEM_ID)
    tray.set_state("duotape-idle", "duotape", NESTED_MENU)
    # The replies and the scheduled clicks are noted in one list, in the order they happen.
    steps: list[tuple[Any, ...]] = []
    monkeypatch.setattr(GLib, "idle_add", lambda _callback, item_id: steps.append(("click", item_id)))

    def steps_of(method: str, arguments: Any) -> list[tuple[Any, ...]]:
        steps.clear()
        return handle_method_call(tray, MENU_INTERFACE, method, arguments, steps)

    no_data = GLib.Variant("i", 0)
    click = GLib.Variant("(isvu)", (PLAY_ITEM_ID, CLICKED_EVENT, no_data, 0))
    assert steps_of("Event", click) == [("reply", None), ("click", PLAY_ITEM_ID)]
    hover = GLib.Variant("(isvu)", (PLAY_ITEM_ID, "hovered", no_data, 0))
    assert steps_of("Event", hover) == [("reply", None)]
    events = [
        (PLAY_ITEM_ID, CLICKED_EVENT, no_data, 0),
        (MEETING_ITEM_ID, "hovered", no_data, 0),
        (OPEN_MEETING_FOLDER_ITEM_ID, CLICKED_EVENT, no_data, 0),
    ]
    assert steps_of("EventGroup", GLib.Variant("(a(isvu))", (events,))) == [
        ("click", PLAY_ITEM_ID),
        ("click", OPEN_MEETING_FOLDER_ITEM_ID),
        ("reply", ("(ai)", ([],))),
    ]
