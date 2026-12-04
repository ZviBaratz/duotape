"""Opening a file through the desktop portal, by descriptor, with xdg-open in a scope as the fallback."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from duotape.file_opener import OPEN_URI_INTERFACE, PORTAL_BUS_NAME, PORTAL_OBJECT_PATH, open_file
from private_bus import PROCESS_START_TIMEOUT_S, READY_LINE, read_line_within, stop_process
from system_requirements import needs_gi
from test_file_manager import QUIET_PERIOD_S, REPLY_TIMEOUT_S, serve_main_loop

# PyGObject's own asyncio support warns on Python 3.14 each time the test runs a main-context iteration.
pytestmark = pytest.mark.filterwarnings("ignore:'asyncio\\..*' is deprecated:DeprecationWarning")
# The fake portal prints each call's file (the descriptor's target), parent window and option names on a line, then
# the handle it returned. It emits the Request's Response on that handle (as the real portal does, from the option's
# token) after RESPONSE_DELAY_S, with RESPONSE_CODE; OLDER_PORTAL makes it return a handle of its own instead.
FAKE_PORTAL_SCRIPT = """
import os
import sys

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib

bus_address, bus_name, object_path, interface_name, response_code, response_delay_s, is_older_portal = sys.argv[1:8]
introspection = (
    f'<node><interface name="{interface_name}">'
    '<method name="OpenFile"><arg type="s" direction="in"/><arg type="h" direction="in"/>'
    '<arg type="a{sv}" direction="in"/><arg type="o" direction="out"/></method>'
    "</interface></node>"
)
REQUEST_PREFIX = "/org/freedesktop/portal/desktop/request"
flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
connection = Gio.DBusConnection.new_for_address_sync(bus_address, flags, None, None)
interface = Gio.DBusNodeInfo.new_for_xml(introspection).interfaces[0]


def on_method_call(_connection, sender, _path, _interface, method, parameters, invocation):
    parent_window, descriptor_index, options = parameters.unpack()
    descriptor = invocation.get_message().get_unix_fd_list().get(descriptor_index)
    target = os.readlink(f"/proc/self/fd/{descriptor}")
    os.close(descriptor)
    print(f"{method} {target} {parent_window!r} {sorted(options)}", flush=True)
    sender_part = sender[1:].replace(".", "_")
    handle = f"{REQUEST_PREFIX}/{sender_part}/{options.get('handle_token', 'none')}"
    if is_older_portal == "yes":
        handle = f"{REQUEST_PREFIX}/{sender_part}/older_portals_own_handle"
    print(f"handle {handle}", flush=True)
    invocation.return_value(GLib.Variant("(o)", (handle,)))

    def emit_response():
        connection.emit_signal(
            sender, handle, "org.freedesktop.portal.Request", "Response",
            GLib.Variant("(ua{sv})", (int(response_code), {})),
        )
        return False

    GLib.timeout_add(int(float(response_delay_s) * 1000), emit_response)


connection.register_object(object_path, interface, on_method_call, None, None)
connection.call_sync(
    "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
    GLib.Variant("(su)", (bus_name, 0)), None, Gio.DBusCallFlags.NONE, -1, None,
)
print("ready", flush=True)
GLib.MainLoop().run()
"""
needs_dbus_daemon = pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")


PORTAL_OPENED = 0
PORTAL_CANCELLED = 1
PORTAL_FAILED = 2
# Long enough that a test sees on_done still waiting before the Response arrives.
SLOW_RESPONSE_DELAY_S = 1.0
HANDLE_TOKEN_PATTERN = re.compile(r"duotape_[0-9a-f]+")


@pytest.fixture
def start_fake_portal(private_bus_address: str) -> Iterator[Callable[..., subprocess.Popen[str]]]:
    started: list[subprocess.Popen[str]] = []

    def start(
        response_code: int = PORTAL_OPENED, response_delay_s: float = 0.0, is_older_portal: bool = False
    ) -> subprocess.Popen[str]:
        arguments = [private_bus_address, PORTAL_BUS_NAME, PORTAL_OBJECT_PATH, OPEN_URI_INTERFACE]
        arguments += [str(response_code), str(response_delay_s), "yes" if is_older_portal else "no"]
        portal = subprocess.Popen(
            [sys.executable, "-c", FAKE_PORTAL_SCRIPT, *arguments], stdout=subprocess.PIPE, text=True
        )
        started.append(portal)
        assert read_line_within(portal.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE
        return portal

    yield start
    for portal in started:
        stop_process(portal)


@pytest.fixture
def fake_portal(start_fake_portal: Callable[..., subprocess.Popen[str]]) -> subprocess.Popen[str]:
    return start_fake_portal()


@pytest.fixture
def meeting_file(tmp_path: Path) -> Path:
    file = tmp_path / "2026-11-26_1000_weekly-sync_mixed.opus"
    file.write_bytes(b"opus")
    return file


@needs_dbus_daemon
@needs_gi
def test_the_portal_gets_a_descriptor_and_no_path(
    private_bus_address: str, fake_portal: subprocess.Popen[str], meeting_file: Path
) -> None:
    fallback_files: list[Path] = []
    done_calls: list[bool] = []
    open_file(
        meeting_file,
        bus_address=private_bus_address,
        open_in_scope=fallback_files.append,
        on_done=lambda: done_calls.append(True),
    )
    assert read_line_within(fake_portal.stdout, REPLY_TIMEOUT_S) == f"OpenFile {meeting_file} '' ['handle_token']"
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert done_calls == [True]
    assert fallback_files == []


@needs_dbus_daemon
@needs_gi
def test_the_clicks_activation_token_reaches_the_portal(
    private_bus_address: str, fake_portal: subprocess.Popen[str], meeting_file: Path
) -> None:
    open_file(
        meeting_file,
        bus_address=private_bus_address,
        open_in_scope=lambda _file: None,
        activation_token="tok-1",
    )
    assert (
        read_line_within(fake_portal.stdout, REPLY_TIMEOUT_S)
        == f"OpenFile {meeting_file} '' ['activation_token', 'handle_token']"
    )


@needs_dbus_daemon
@needs_gi
def test_without_a_portal_xdg_open_runs_in_a_scope(private_bus_address: str, meeting_file: Path) -> None:
    fallback_files: list[Path] = []
    done_calls: list[bool] = []
    open_file(
        meeting_file,
        bus_address=private_bus_address,
        open_in_scope=fallback_files.append,
        on_done=lambda: done_calls.append(True),
    )
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert fallback_files == [meeting_file]
    assert done_calls == [True]


@needs_gi
def test_an_unreachable_bus_falls_back_at_once(meeting_file: Path) -> None:
    fallback_files: list[Path] = []
    done_calls: list[bool] = []
    open_file(
        meeting_file,
        bus_address="unix:abstract=duotape-test-no-such-bus",
        open_in_scope=fallback_files.append,
        on_done=lambda: done_calls.append(True),
    )
    assert fallback_files == [meeting_file]
    assert done_calls == [True]


def test_a_file_gone_before_the_click_is_logged_not_raised(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    fallback_files: list[Path] = []
    done_calls: list[bool] = []
    with caplog.at_level(logging.WARNING):
        open_file(
            tmp_path / "gone_mixed.opus",
            open_in_scope=fallback_files.append,
            on_done=lambda: done_calls.append(True),
        )
    assert fallback_files == []
    assert done_calls == [True]
    assert "cannot open" in caplog.text


def test_open_file_refuses_a_link(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    # A link planted in a meeting folder must not open what it points to. The bus is unreachable on purpose: if the
    # link were followed, the fallback would get it, and no real portal is ever asked.
    target = tmp_path / "elsewhere.txt"
    target.write_text("outside the meeting folder")
    link = tmp_path / "meeting_mixed.opus"
    link.symlink_to(target)
    fallback_files: list[Path] = []
    done_calls: list[bool] = []
    with caplog.at_level(logging.WARNING):
        open_file(
            link,
            bus_address="unix:abstract=duotape-test-no-such-bus",
            open_in_scope=fallback_files.append,
            on_done=lambda: done_calls.append(True),
        )
    assert fallback_files == []
    assert done_calls == [True]
    assert "cannot open" in caplog.text


def count_open_descriptors() -> int:
    return len(os.listdir("/proc/self/fd"))


def raise_from_fallback(_file: Path) -> None:
    raise RuntimeError("fallback failed")


@needs_dbus_daemon
@needs_gi
@pytest.mark.parametrize("missing_token", [None, ""])
def test_a_missing_activation_token_sends_no_option_and_leaks_no_descriptor(
    private_bus_address: str, fake_portal: subprocess.Popen[str], meeting_file: Path, missing_token: str | None
) -> None:
    descriptors_before = count_open_descriptors()
    done_calls: list[bool] = []
    open_file(
        meeting_file,
        bus_address=private_bus_address,
        open_in_scope=lambda _file: None,
        activation_token=missing_token,
        on_done=lambda: done_calls.append(True),
    )
    assert read_line_within(fake_portal.stdout, REPLY_TIMEOUT_S) == f"OpenFile {meeting_file} '' ['handle_token']"
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    # The Response can come before the reply is handled; let the reply's callback run and release the connection.
    serve_main_loop(until=lambda: False, timeout_s=QUIET_PERIOD_S)
    assert count_open_descriptors() <= descriptors_before


@needs_gi
def test_on_done_runs_once_when_the_fallback_raises_for_an_unreachable_bus(meeting_file: Path) -> None:
    done_calls: list[bool] = []
    with pytest.raises(RuntimeError):
        open_file(
            meeting_file,
            bus_address="unix:abstract=duotape-test-no-such-bus",
            open_in_scope=raise_from_fallback,
            on_done=lambda: done_calls.append(True),
        )
    assert done_calls == [True]


@needs_dbus_daemon
@needs_gi
def test_on_done_runs_once_when_the_fallback_raises_after_a_failed_call(
    private_bus_address: str, meeting_file: Path
) -> None:
    done_calls: list[bool] = []
    open_file(
        meeting_file,
        bus_address=private_bus_address,
        open_in_scope=raise_from_fallback,
        on_done=lambda: done_calls.append(True),
    )
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert done_calls == [True]


def collect_opens(private_bus_address: str, meeting_file: Path) -> tuple[list[Path], list[bool]]:
    fallback_files: list[Path] = []
    done_calls: list[bool] = []
    open_file(
        meeting_file,
        bus_address=private_bus_address,
        open_in_scope=fallback_files.append,
        on_done=lambda: done_calls.append(True),
    )
    return fallback_files, done_calls


@needs_dbus_daemon
@needs_gi
def test_the_portal_gets_a_handle_token(
    private_bus_address: str, fake_portal: subprocess.Popen[str], meeting_file: Path
) -> None:
    collect_opens(private_bus_address, meeting_file)
    assert read_line_within(fake_portal.stdout, REPLY_TIMEOUT_S) == f"OpenFile {meeting_file} '' ['handle_token']"
    # read_line_within's select cannot see a line the first read already buffered, so this one reads directly.
    handle_line = fake_portal.stdout.readline().strip()
    assert handle_line.startswith("handle /org/freedesktop/portal/desktop/request/")
    token = handle_line.rsplit("/", 1)[1]
    assert HANDLE_TOKEN_PATTERN.fullmatch(token)
    # The portal got a descriptor and no path: the line names no path but the descriptor's target.
    assert str(meeting_file.parent) not in handle_line


@needs_dbus_daemon
@needs_gi
def test_on_done_waits_for_the_portals_response(
    private_bus_address: str, start_fake_portal: Callable[..., subprocess.Popen[str]], meeting_file: Path
) -> None:
    fake_portal = start_fake_portal(response_delay_s=SLOW_RESPONSE_DELAY_S)
    fallback_files, done_calls = collect_opens(private_bus_address, meeting_file)
    assert read_line_within(fake_portal.stdout, REPLY_TIMEOUT_S).startswith("OpenFile")
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=QUIET_PERIOD_S)
    assert done_calls == []
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    assert done_calls == [True]
    assert fallback_files == []


@needs_dbus_daemon
@needs_gi
def test_a_cancelled_chooser_still_ends_the_open(
    private_bus_address: str, start_fake_portal: Callable[..., subprocess.Popen[str]], meeting_file: Path
) -> None:
    start_fake_portal(response_code=PORTAL_CANCELLED)
    fallback_files, done_calls = collect_opens(private_bus_address, meeting_file)
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert done_calls == [True]
    assert fallback_files == []


@needs_dbus_daemon
@needs_gi
def test_a_failed_open_is_logged_and_ends_without_the_fallback(
    private_bus_address: str,
    start_fake_portal: Callable[..., subprocess.Popen[str]],
    meeting_file: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    start_fake_portal(response_code=PORTAL_FAILED)
    with caplog.at_level(logging.WARNING):
        fallback_files, done_calls = collect_opens(private_bus_address, meeting_file)
        serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    assert done_calls == [True]
    assert fallback_files == []
    assert "failed" in caplog.text


@needs_dbus_daemon
@needs_gi
def test_an_older_portals_handle_is_followed(
    private_bus_address: str, start_fake_portal: Callable[..., subprocess.Popen[str]], meeting_file: Path
) -> None:
    start_fake_portal(response_delay_s=SLOW_RESPONSE_DELAY_S, is_older_portal=True)
    fallback_files, done_calls = collect_opens(private_bus_address, meeting_file)
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=QUIET_PERIOD_S)
    assert done_calls == []
    serve_main_loop(until=lambda: bool(done_calls), timeout_s=REPLY_TIMEOUT_S)
    serve_main_loop(until=lambda: len(done_calls) > 1, timeout_s=QUIET_PERIOD_S)
    assert done_calls == [True]
    assert fallback_files == []
