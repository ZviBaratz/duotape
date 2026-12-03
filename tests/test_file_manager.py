"""Opening a folder outside the session's unit: over D-Bus, or with xdg-open in a scope of its own."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from duotape.file_manager import FILE_MANAGER_BUS_NAME, FILE_MANAGER_OBJECT_PATH, open_folder, open_in_scope
from private_bus import PROCESS_START_TIMEOUT_S, READY_LINE, read_line_within, stop_process
from system_requirements import needs_gi

# PyGObject's own asyncio support warns on Python 3.14 each time the test runs a main-context iteration.
pytestmark = pytest.mark.filterwarnings("ignore:'asyncio\\..*' is deprecated:DeprecationWarning")
# The fake file manager prints each call's folders and startup id on a line of its own.
FAKE_FILE_MANAGER_SCRIPT = """
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

bus_address, bus_name, object_path = sys.argv[1:4]
introspection = (
    f'<node><interface name="{bus_name}">'
    '<method name="ShowFolders"><arg type="as" direction="in"/><arg type="s" direction="in"/></method>'
    "</interface></node>"
)
flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
connection = Gio.DBusConnection.new_for_address_sync(bus_address, flags, None, None)
interface = Gio.DBusNodeInfo.new_for_xml(introspection).interfaces[0]


def on_method_call(_connection, _sender, _path, _interface, method, parameters, invocation):
    folder_uris, startup_id = parameters.unpack()
    print(f"{method} {' '.join(folder_uris)} {startup_id!r}", flush=True)
    invocation.return_value(None)


connection.register_object(object_path, interface, on_method_call, None, None)
connection.call_sync(
    "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
    GLib.Variant("(su)", (bus_name, 0)), None, Gio.DBusCallFlags.NONE, -1, None,
)
print("ready", flush=True)
GLib.MainLoop().run()
"""
# How long the tests let the main loop run for the file manager's answer.
REPLY_TIMEOUT_S = 5
# How long a test waits to be sure no fallback follows an answer.
QUIET_PERIOD_S = 0.3


def serve_main_loop(until: Callable[[], bool], timeout_s: float) -> None:
    """Run the default main context, where the call's answer arrives, until ``until`` holds or time runs out."""
    from gi.repository import GLib

    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout_s
    while not until() and time.monotonic() < deadline:
        context.iteration(False)
        time.sleep(0.01)


@pytest.fixture
def fake_file_manager(private_bus_address: str) -> Iterator[subprocess.Popen[str]]:
    arguments = [private_bus_address, FILE_MANAGER_BUS_NAME, FILE_MANAGER_OBJECT_PATH]
    file_manager = subprocess.Popen(
        [sys.executable, "-c", FAKE_FILE_MANAGER_SCRIPT, *arguments], stdout=subprocess.PIPE, text=True
    )
    assert read_line_within(file_manager.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE
    yield file_manager
    stop_process(file_manager)


@pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
@needs_gi
def test_the_file_manager_is_asked_over_dbus(
    private_bus_address: str, fake_file_manager: subprocess.Popen[str], tmp_path: Path
) -> None:
    # The bus starts the file manager in a unit of its own, and no process gets the folder in its arguments.
    folder = tmp_path / "2026-11-26_1000_weekly-sync"
    folder.mkdir()
    fallback_folders: list[Path] = []
    open_folder(folder, bus_address=private_bus_address, open_in_scope=fallback_folders.append)
    assert read_line_within(fake_file_manager.stdout, REPLY_TIMEOUT_S) == f"ShowFolders {folder.as_uri()} ''"
    serve_main_loop(until=lambda: bool(fallback_folders), timeout_s=QUIET_PERIOD_S)
    assert fallback_folders == []


@pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
@needs_gi
def test_the_activation_token_is_the_startup_id(
    private_bus_address: str, fake_file_manager: subprocess.Popen[str], tmp_path: Path
) -> None:
    open_folder(tmp_path, bus_address=private_bus_address, open_in_scope=lambda _folder: None, activation_token="tok-1")
    assert read_line_within(fake_file_manager.stdout, REPLY_TIMEOUT_S) == f"ShowFolders {tmp_path.as_uri()} 'tok-1'"


@pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
@needs_gi
def test_open_folder_says_when_it_is_done_after_a_reply(
    private_bus_address: str, fake_file_manager: subprocess.Popen[str], tmp_path: Path
) -> None:
    fallback_folders: list[Path] = []
    done_calls: list[bool] = []
    open_folder(
        tmp_path,
        bus_address=private_bus_address,
        open_in_scope=fallback_folders.append,
        on_done=lambda: done_calls.append(True),
    )
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert done_calls == [True]
    assert fallback_folders == []


@pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
@needs_gi
def test_open_folder_says_when_it_is_done_after_the_fallback(private_bus_address: str, tmp_path: Path) -> None:
    fallback_folders: list[Path] = []
    done_calls: list[bool] = []
    open_folder(
        tmp_path,
        bus_address=private_bus_address,
        open_in_scope=fallback_folders.append,
        on_done=lambda: done_calls.append(True),
    )
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert done_calls == [True]
    assert fallback_folders == [tmp_path]


@needs_gi
def test_open_folder_says_when_it_is_done_for_an_unreachable_bus(tmp_path: Path) -> None:
    done_calls: list[bool] = []
    open_folder(
        tmp_path,
        bus_address="unix:abstract=duotape-test-no-such-bus",
        open_in_scope=lambda _folder: None,
        on_done=lambda: done_calls.append(True),
    )
    assert done_calls == [True]


@pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
@needs_gi
def test_without_a_file_manager_on_the_bus_xdg_open_runs_in_a_scope(private_bus_address: str, tmp_path: Path) -> None:
    fallback_folders: list[Path] = []
    open_folder(tmp_path, bus_address=private_bus_address, open_in_scope=fallback_folders.append)
    serve_main_loop(until=lambda: bool(fallback_folders), timeout_s=REPLY_TIMEOUT_S)
    assert fallback_folders == [tmp_path]


@needs_gi
def test_an_unreachable_bus_falls_back_at_once(tmp_path: Path) -> None:
    fallback_folders: list[Path] = []
    open_folder(tmp_path, bus_address="unix:abstract=duotape-test-no-such-bus", open_in_scope=fallback_folders.append)
    assert fallback_folders == [tmp_path]


class RecordedLaunches:
    """Stands in for subprocess.Popen, and records each command instead of running it."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], **_options: object) -> None:
        self.commands.append(command)


def test_xdg_open_runs_in_a_scope_of_its_own(tmp_path: Path) -> None:
    # A child of the session sits in the session unit's cgroup, and is stopped with the recording.
    launches = RecordedLaunches()
    open_in_scope(tmp_path, popen=launches, which=lambda name: f"/usr/bin/{name}")
    (command,) = launches.commands
    assert command[:4] == ["systemd-run", "--user", "--scope", "--quiet"]
    assert command[-3:] == ["--", "xdg-open", str(tmp_path)]


def test_without_xdg_open_nothing_is_launched(tmp_path: Path) -> None:
    launches = RecordedLaunches()
    open_in_scope(tmp_path, popen=launches, which=lambda _name: None)
    assert launches.commands == []


def raise_from_fallback(_folder: Path) -> None:
    raise RuntimeError("fallback failed")


@needs_gi
def test_on_done_runs_once_when_the_fallback_raises_for_an_unreachable_bus(tmp_path: Path) -> None:
    done_calls: list[bool] = []
    with pytest.raises(RuntimeError):
        open_folder(
            tmp_path,
            bus_address="unix:abstract=duotape-test-no-such-bus",
            open_in_scope=raise_from_fallback,
            on_done=lambda: done_calls.append(True),
        )
    assert done_calls == [True]


@pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
@needs_gi
def test_on_done_runs_once_when_the_fallback_raises_after_a_failed_call(
    private_bus_address: str, tmp_path: Path
) -> None:
    done_calls: list[bool] = []
    open_folder(
        tmp_path,
        bus_address=private_bus_address,
        open_in_scope=raise_from_fallback,
        on_done=lambda: done_calls.append(True),
    )
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert done_calls == [True]
