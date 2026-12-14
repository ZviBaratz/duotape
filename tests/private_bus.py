"""A private D-Bus bus for tests, helpers to run fake services on it in child processes, and to serve the main loop.

PyGObject is imported only inside ``serve_main_loop``, so the modules that import this one load without it.
"""

from __future__ import annotations

import select
import shutil
import subprocess
import time
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import IO

import pytest

from system_requirements import needs_dbus_daemon, needs_gi

DBUS_DAEMON = shutil.which("dbus-daemon")
PROCESS_EXIT_TIMEOUT_S = 5
PROCESS_START_TIMEOUT_S = 10
READY_LINE = "ready"
# How long a test waits for an answer over the bus, or lets the main loop run for one by default.
REPLY_TIMEOUT_S = 5
# The pause between two main-context iterations while ``serve_main_loop`` waits.
MAIN_LOOP_POLL_INTERVAL_S = 0.01
# The marks of a module whose tests serve the main loop against a private bus.
PRIVATE_BUS_MAIN_LOOP_MARKS = [
    # PyGObject's own asyncio support warns on Python 3.14 each time the test runs a main-context iteration.
    pytest.mark.filterwarnings("ignore:'asyncio\\..*' is deprecated:DeprecationWarning"),
    # Gio's register_object is deprecated in favour of a variant that PyGObject does not expose yet.
    pytest.mark.filterwarnings("ignore:Gio.DBusConnection.register_object is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:GLib.unix_signal_add_full is deprecated"),
    needs_dbus_daemon,
    needs_gi,
]
# A bus of its own, whose only service files are the test's own; nothing on it is started on demand. Its socket is
# abstract, because a socket file's path may hold only 107 bytes and a temporary folder's path can be longer.
PRIVATE_BUS_CONFIG = """<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:abstract=duotape-test-{bus_id}</listen>
  <auth>EXTERNAL</auth>
  <servicedir>{service_dir}</servicedir>
  <policy context="default">
    <allow send_destination="*"/>
    <allow receive_sender="*"/>
    <allow own="*"/>
  </policy>
</busconfig>
"""


def read_line_within(stream: IO[str] | None, timeout_s: float) -> str:
    """Return a child's next output line, or an empty string when none comes in time."""
    assert stream is not None
    is_readable, _, _ = select.select([stream], [], [], timeout_s)
    return stream.readline().strip() if is_readable else ""


def stop_process(process: subprocess.Popen[str]) -> None:
    process.terminate()
    try:
        process.wait(timeout=PROCESS_EXIT_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    if process.stdout is not None:
        process.stdout.close()


def serve_main_loop(until: Callable[[], bool], timeout_s: float = REPLY_TIMEOUT_S) -> None:
    """Run the default main context, where answers, signals and timers arrive, until ``until`` holds or time runs out.

    Parameters
    ----------
    until
        Asked before each iteration; serving stops once it returns true.
    timeout_s
        The longest it serves, in seconds.
    """
    from gi.repository import GLib

    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout_s
    while not until() and time.monotonic() < deadline:
        context.iteration(False)
        time.sleep(MAIN_LOOP_POLL_INTERVAL_S)


def raise_from_fallback(_path: Path) -> None:
    """Stand in for ``open_in_scope`` as a fallback that fails, after the bus call did not open the path.

    Parameters
    ----------
    _path
        The folder or file to open (unused).

    Raises
    ------
    RuntimeError
        Always.
    """
    raise RuntimeError("fallback failed")


@pytest.fixture
def service_dir(tmp_path: Path) -> Path:
    """The private bus's folder of service files; a test writes one before asking for the bus."""
    folder = tmp_path / "services"
    folder.mkdir()
    return folder


@pytest.fixture
def private_bus_address(tmp_path: Path, service_dir: Path) -> Iterator[str]:
    config_file = tmp_path / "bus.conf"
    bus_config = PRIVATE_BUS_CONFIG.format(bus_id=uuid.uuid4().hex, service_dir=service_dir)
    config_file.write_text(bus_config, encoding="utf-8")
    daemon = subprocess.Popen(
        [str(DBUS_DAEMON), f"--config-file={config_file}", "--nofork", "--nopidfile", "--print-address=1"],
        stdout=subprocess.PIPE,
        text=True,
    )
    address = read_line_within(daemon.stdout, PROCESS_START_TIMEOUT_S)
    if not address:
        stop_process(daemon)
        pytest.fail("the private bus did not start")
    yield address
    stop_process(daemon)
