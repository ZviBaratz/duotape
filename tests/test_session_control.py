"""The supervisor's D-Bus control: ``duotape discard`` calls it, over a private bus."""

from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from duotape import session_control
from duotape.session_control import SessionControlError, request_discard, serve_session_control
from private_bus import PROCESS_START_TIMEOUT_S, READY_LINE, read_line_within, stop_process
from system_requirements import needs_gi

pytestmark = [
    pytest.mark.filterwarnings("ignore:'asyncio\\..*' is deprecated:DeprecationWarning"),
    # Gio's register_object is deprecated in favour of a variant that PyGObject does not expose yet.
    pytest.mark.filterwarnings("ignore:Gio.DBusConnection.register_object is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:GLib.unix_signal_add_full is deprecated"),
    pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed"),
    needs_gi,
]
SOURCE_DIR = Path(__file__).resolve().parent.parent / "src"
ANSWER_PREFIX = "answered:"
# A supervisor of its own: it serves the control, answers each discard with the ID it was given, and runs until stopped.
# The control asks for its bus name without waiting for the bus to grant it, so the supervisor says it is ready only
# once the bus names an owner: a call made before that finds nobody serving (ServiceUnknown), and one made while the
# test holds the supervisor stopped would find nobody for good.
SUPERVISOR_SCRIPT = f"""
import sys

from gi.repository import Gio, GLib

from duotape.session_bus import connect
from duotape.session_control import SESSION_CONTROL_BUS_NAME, serve_session_control

bus_address = sys.argv[1]
control = serve_session_control(lambda invocation_id: "{ANSWER_PREFIX}" + invocation_id, bus_address=bus_address)


def say_ready_once_the_name_is_owned(_connection, _name, _owner):
    print("{READY_LINE}", flush=True)


name_watch_connection = connect(Gio, bus_address)
Gio.bus_watch_name_on_connection(
    name_watch_connection, SESSION_CONTROL_BUS_NAME, Gio.BusNameWatcherFlags.NONE,
    say_ready_once_the_name_is_owned, None,
)
GLib.MainLoop().run()
"""
FAILING_SUPERVISOR_SCRIPT = SUPERVISOR_SCRIPT.replace(
    f'lambda invocation_id: "{ANSWER_PREFIX}" + invocation_id', "lambda invocation_id: 1 / 0"
)


@pytest.fixture
def supervisor(private_bus_address: str) -> Iterator[subprocess.Popen[str]]:
    process = subprocess.Popen(
        [sys.executable, "-c", SUPERVISOR_SCRIPT, private_bus_address],
        stdout=subprocess.PIPE,
        text=True,
        env={"PYTHONPATH": str(SOURCE_DIR)},
    )
    assert read_line_within(process.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE
    yield process
    stop_process(process)


def test_a_discard_call_reaches_the_handler_and_returns_its_answer(
    private_bus_address: str, supervisor: subprocess.Popen[str]
) -> None:
    assert request_discard("abc123", bus_address=private_bus_address) == f"{ANSWER_PREFIX}abc123"


def test_a_call_with_no_supervisor_raises_session_control_error(private_bus_address: str) -> None:
    with pytest.raises(SessionControlError):
        request_discard("abc123", bus_address=private_bus_address)


def test_a_service_that_cannot_take_the_name_returns_without_raising(
    private_bus_address: str, supervisor: subprocess.Popen[str]
) -> None:
    second_control = serve_session_control(lambda _invocation_id: "second", bus_address=private_bus_address)
    second_control.close()
    # The first supervisor still owns the name, and still answers.
    assert request_discard("abc123", bus_address=private_bus_address) == f"{ANSWER_PREFIX}abc123"


def test_a_call_that_gets_no_reply_is_not_a_missing_supervisor(
    private_bus_address: str, supervisor: subprocess.Popen[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(session_control, "DISCARD_CALL_TIMEOUT_MS", 1)
    # A supervisor busy in a step of its own: it is stopped, so the call is delivered and never answered.
    os.kill(supervisor.pid, signal.SIGSTOP)
    try:
        with pytest.raises(SessionControlError) as raised:
            request_discard("abc123", bus_address=private_bus_address)
    finally:
        os.kill(supervisor.pid, signal.SIGCONT)
    assert raised.value.is_supervisor_missing is False


def test_a_call_with_no_supervisor_says_the_supervisor_is_missing(private_bus_address: str) -> None:
    with pytest.raises(SessionControlError) as raised:
        request_discard("abc123", bus_address=private_bus_address)
    assert raised.value.is_supervisor_missing is True


def test_a_handler_that_raises_answers_with_a_dbus_error(private_bus_address: str) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", FAILING_SUPERVISOR_SCRIPT, private_bus_address],
        stdout=subprocess.PIPE,
        text=True,
        env={"PYTHONPATH": str(SOURCE_DIR)},
    )
    try:
        assert read_line_within(process.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE
        with pytest.raises(SessionControlError) as raised:
            request_discard("abc123", bus_address=private_bus_address)
    finally:
        stop_process(process)
    assert "could not handle" in str(raised.value)
    assert raised.value.is_supervisor_missing is False


def test_an_unreachable_bus_serves_nothing_and_does_not_raise(tmp_path: Path) -> None:
    control = serve_session_control(lambda _invocation_id: "unused", bus_address=f"unix:path={tmp_path}/none")
    control.close()
