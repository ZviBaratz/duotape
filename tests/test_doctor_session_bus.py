"""``doctor``'s checks of the session bus (the tray, the notification server), asked over a private bus."""

from __future__ import annotations

import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from duotape import session_bus_checks
from duotape.session_bus_checks import (
    NOTIFICATIONS_BUS_NAME,
    notification_server_present,
    read_tray_host_presence,
    tray_host_present,
)
from duotape.tray_protocol import WATCHER_BUS_NAME, WATCHER_OBJECT_PATH
from private_bus import PROCESS_START_TIMEOUT_S, READY_LINE, read_line_within, stop_process

pytest.importorskip("gi")
pytestmark = pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
NO_BUS_ADDRESS = "unix:path=/nonexistent/duotape-test-bus"

# Run in a child process, so its main loop answers while the test blocks in the check's call.
FAKE_WATCHER_SCRIPT = """
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

bus_address, watcher_name, object_path, host_answer = sys.argv[1:5]
introspection = (
    f'<node><interface name="{watcher_name}">'
    '<property name="IsStatusNotifierHostRegistered" type="b" access="read"/>'
    "</interface></node>"
)
flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
connection = Gio.DBusConnection.new_for_address_sync(bus_address, flags, None, None)
interface = Gio.DBusNodeInfo.new_for_xml(introspection).interfaces[0]


def get_property(_connection, _sender, _path, _interface, _name):
    return GLib.Variant("b", host_answer == "yes")


connection.register_object(object_path, interface, None, get_property, None)
connection.call_sync(
    "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
    GLib.Variant("(su)", (watcher_name, 0)), None, Gio.DBusCallFlags.NONE, -1, None,
)
print("ready", flush=True)
GLib.MainLoop().run()
"""


@pytest.fixture
def start_fake_watcher(private_bus_address: str) -> Iterator[Callable[..., None]]:
    watchers: list[subprocess.Popen[str]] = []

    def start(*, is_host_registered: bool, bus_name: str = WATCHER_BUS_NAME) -> None:
        host_answer = "yes" if is_host_registered else "no"
        arguments = [private_bus_address, bus_name, WATCHER_OBJECT_PATH, host_answer]
        watcher = subprocess.Popen(
            [sys.executable, "-c", FAKE_WATCHER_SCRIPT, *arguments], stdout=subprocess.PIPE, text=True
        )
        watchers.append(watcher)
        assert read_line_within(watcher.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE

    yield start
    for watcher in watchers:
        stop_process(watcher)


def test_no_watcher_is_no_tray(private_bus_address: str) -> None:
    assert tray_host_present(private_bus_address) is False


def test_a_watcher_with_no_host_is_no_tray(private_bus_address: str, start_fake_watcher) -> None:
    # The tray icon gives up when no host draws icons, so doctor must not report a tray that will not show.
    start_fake_watcher(is_host_registered=False)
    assert tray_host_present(private_bus_address) is False


def test_a_watcher_with_a_host_is_a_tray(private_bus_address: str, start_fake_watcher) -> None:
    start_fake_watcher(is_host_registered=True)
    assert tray_host_present(private_bus_address) is True


def test_the_tray_presence_says_no_without_a_watcher_or_without_a_host(
    private_bus_address: str, start_fake_watcher
) -> None:
    assert read_tray_host_presence(private_bus_address) is False
    start_fake_watcher(is_host_registered=False)
    assert read_tray_host_presence(private_bus_address) is False


def test_the_tray_presence_says_yes_with_a_host(private_bus_address: str, start_fake_watcher) -> None:
    start_fake_watcher(is_host_registered=True)
    assert read_tray_host_presence(private_bus_address) is True


def test_the_tray_presence_cannot_tell_without_a_bus() -> None:
    assert read_tray_host_presence(NO_BUS_ADDRESS) is None
    assert tray_host_present(NO_BUS_ADDRESS) is False  # doctor's answer stays "no tray"


def test_the_tray_presence_cannot_tell_without_pygobject(
    private_bus_address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_bus_checks, "_load_gio", lambda: None)
    assert read_tray_host_presence(private_bus_address) is None
    assert tray_host_present(private_bus_address) is False


def test_no_notification_server_on_the_bus(private_bus_address: str) -> None:
    assert notification_server_present(private_bus_address) is False


def test_a_running_notification_server(private_bus_address: str, start_fake_watcher) -> None:
    # Any owner of the name will do; the fake watcher's process takes it.
    start_fake_watcher(is_host_registered=False, bus_name=NOTIFICATIONS_BUS_NAME)
    assert notification_server_present(private_bus_address) is True


@pytest.fixture
def activatable_notification_server(service_dir: Path) -> None:
    # A server the bus would start on the first notification, as mako and dunst are installed. It is never started.
    service_file = service_dir / f"{NOTIFICATIONS_BUS_NAME}.service"
    service_file.write_text(f"[D-BUS Service]\nName={NOTIFICATIONS_BUS_NAME}\nExec=/bin/false\n", encoding="utf-8")


def test_a_notification_server_the_bus_can_start(activatable_notification_server, private_bus_address: str) -> None:
    assert notification_server_present(private_bus_address) is True
