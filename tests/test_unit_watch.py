"""``UnitWatch`` follows the session and transcription units through a fake systemd on a private bus."""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator

import pytest

from duotape import unit_watch
from duotape.unit_watch import STATE_WHEN_UNKNOWN_AT_START, UnitWatch
from private_bus import PROCESS_START_TIMEOUT_S, READY_LINE, read_line_within, stop_process
from system_requirements import needs_gi

pytestmark = [
    pytest.mark.filterwarnings("ignore:'asyncio\\..*' is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:Gio.DBusConnection.register_object is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:GLib.unix_signal_add_full is deprecated"),
    pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed"),
    needs_gi,
]
SESSION_UNIT_NAME = "duotape-session.service"
TRANSCRIPTION_UNIT_NAME = "duotape-transcribe-0001.service"
UNRELATED_UNIT_NAME = "obs.service"
REPLY_TIMEOUT_S = 5
QUIET_PERIOD_S = 0.4
# Shorter than the fake's slow replies, so a slow call times out.
TEST_CALL_TIMEOUT_MS = 200
NO_SYSTEMD_BUS_ADDRESS = "unix:path=/nonexistent/duotape-test-bus"
# What the bus answers a call to a name nobody owns, as while a user manager re-executes.
MANAGER_MISSING_ERRORS = ["org.freedesktop.DBus.Error.ServiceUnknown", "org.freedesktop.DBus.Error.NameHasNoOwner"]
# What the bus answers when the manager's reply never came: no answer, so the state is unknown.
NO_REPLY_ERROR = "org.freedesktop.DBus.Error.NoReply"
# A fake user manager. Its arguments are the bus address, each unit that exists at the start as ``name=state``, and
# optionally ``slow=subscribe``, ``slow=getunit`` or ``slow=get`` (see ``slow`` below) and
# ``getunit_error=<D-Bus error name>`` (see ``fail-getunit`` below). Like systemd, it keeps a set of subscribed clients
# (``AlreadySubscribed`` for a second ``Subscribe``, ``NotSubscribed`` for an unmatched ``Unsubscribe``) and sends
# ``UnitNew``, ``UnitRemoved`` and ``PropertiesChanged`` to them only. ``Properties.Get`` on the path of an unloaded
# unit loads a stub: it answers "inactive" and sends ``UnitNew``, then ``UnitRemoved``. Its stdin lines:
# ``new <unit> <state>``, ``state <unit> <state>`` (signals), ``silent <unit> <state>`` (no signal), ``invalidate <unit>
# <state>`` (``ActiveState`` listed as invalidated), ``remove <unit>``, ``vanish <unit>`` (removed without a signal),
# ``stub <unit>`` (an unloaded unit's object appears, with a ``UnitNew``), ``unload <unit>`` (no longer loaded, its
# object still answers ``Get``, no signal), ``invalidate-unloaded <unit>``, ``race <unit> <state>`` (the unit changes
# state, with a signal, right after the next ``Get`` of it is answered), ``slow subscribe|getunit|get|none`` (that
# call then takes 0.6 s to answer, longer than the tests' call timeout; a slow ``Subscribe`` still subscribes),
# ``fail-getunit <D-Bus error name>|none`` (``GetUnit`` then fails with that error), ``release manager`` (the fake gives
# up the manager's bus name, as a re-executing user manager does for a moment).
FAKE_SYSTEMD_SCRIPT = """
import sys
import time

from gi.repository import Gio, GLib

MANAGER_NAME = "org.freedesktop.systemd1"
MANAGER_PATH = "/org/freedesktop/systemd1"
MANAGER_INTERFACE = "org.freedesktop.systemd1.Manager"
UNIT_INTERFACE = "org.freedesktop.systemd1.Unit"
PROPERTIES_INTERFACE = "org.freedesktop.DBus.Properties"
MANAGER_XML = (
    f'<node><interface name="{MANAGER_INTERFACE}">'
    '<method name="Subscribe"/><method name="Unsubscribe"/>'
    '<method name="GetUnit"><arg type="s" direction="in"/><arg type="o" direction="out"/></method>'
    '<method name="ListUnitsByPatterns"><arg type="as" direction="in"/><arg type="as" direction="in"/>'
    '<arg type="a(ssssssouso)" direction="out"/></method>'
    '<signal name="UnitNew"><arg type="s"/><arg type="o"/></signal>'
    '<signal name="UnitRemoved"><arg type="s"/><arg type="o"/></signal>'
    "</interface></node>"
)
UNIT_XML = (
    f'<node><interface name="{UNIT_INTERFACE}">'
    '<property name="ActiveState" type="s" access="read"/></interface></node>'
)
SLOW_REPLY_S = 0.6

bus_address = sys.argv[1]
arguments = dict(argument.split("=") for argument in sys.argv[2:])
slow = arguments.pop("slow", "none")
getunit_error = arguments.pop("getunit_error", "none")
states = arguments
registrations = {}
unloaded_units = set()
races = {}
subscribers = set()
flags = Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION
connection = Gio.DBusConnection.new_for_address_sync(bus_address, flags, None, None)
unit_interface = Gio.DBusNodeInfo.new_for_xml(UNIT_XML).interfaces[0]


def path_of(name):
    return "/org/freedesktop/systemd1/unit/" + name.replace("-", "_2d").replace(".", "_2e")


def send_to_subscribers(path, interface, signal, parameters):
    # One copy on the bus while any client is subscribed, as systemd does: every client that listens receives it.
    if subscribers:
        connection.emit_signal(None, path, interface, signal, parameters)


def emit_manager_signal(signal, name):
    send_to_subscribers(MANAGER_PATH, MANAGER_INTERFACE, signal, GLib.Variant("(so)", (name, path_of(name))))


def load_stub(name):
    emit_manager_signal("UnitNew", name)
    emit_manager_signal("UnitRemoved", name)
    return False


def change_state_now(name, state):
    states[name] = state
    emit_state(name, False)
    return False


def get_unit_property(_connection, _sender, path, _interface, _property):
    if slow == "get":
        time.sleep(SLOW_REPLY_S)
    name = next(name for name in [*states, *unloaded_units] if path_of(name) == path)
    if name not in states:
        GLib.idle_add(load_stub, name)
        return GLib.Variant("s", "inactive")
    reply = GLib.Variant("s", states[name])
    if name in races:
        GLib.idle_add(change_state_now, name, races.pop(name))  # the unit changes right after this answer
    return reply


def register_unit(name):
    registrations[name] = connection.register_object(path_of(name), unit_interface, None, get_unit_property, None)


def emit_state(name, is_invalidated):
    changed = {} if is_invalidated else {"ActiveState": GLib.Variant("s", states[name])}
    invalidated = ["ActiveState"] if is_invalidated else []
    send_to_subscribers(
        path_of(name), PROPERTIES_INTERFACE, "PropertiesChanged",
        GLib.Variant("(sa{sv}as)", (UNIT_INTERFACE, changed, invalidated)),
    )


def on_manager_call(_connection, sender, _path, _interface, method, parameters, invocation):
    if method == "Subscribe":
        if slow == "subscribe":
            time.sleep(SLOW_REPLY_S)
        if sender in subscribers:
            invocation.return_dbus_error("org.freedesktop.systemd1.AlreadySubscribed", "Already subscribed.")
            return
        subscribers.add(sender)
        invocation.return_value(None)
    elif method == "Unsubscribe":
        if sender not in subscribers:
            invocation.return_dbus_error("org.freedesktop.systemd1.NotSubscribed", "Not subscribed.")
            return
        subscribers.discard(sender)
        invocation.return_value(None)
    elif method == "GetUnit":
        if getunit_error != "none":
            invocation.return_dbus_error(getunit_error, "The manager is not on the bus.")
            return
        if slow == "getunit":
            time.sleep(SLOW_REPLY_S)
        name = parameters.unpack()[0]
        if name in states:
            invocation.return_value(GLib.Variant("(o)", (path_of(name),)))
        else:
            invocation.return_dbus_error("org.freedesktop.systemd1.NoSuchUnit", f"Unit {name} not loaded.")
    else:
        patterns = parameters.unpack()[1]
        rows = [
            (name, "", "loaded", state, "", "", path_of(name), 0, "", "/")
            for name, state in states.items()
            if any(GLib.pattern_match_simple(pattern, name) for pattern in patterns)
        ]
        invocation.return_value(GLib.Variant("(a(ssssssouso))", (rows,)))


def on_stdin_line(stream, _condition):
    global slow, getunit_error
    words = stream.readline().split()
    if not words:
        return True
    command, name = words[0], words[1]
    if command == "new":
        states[name] = words[2]
        register_unit(name)
        emit_manager_signal("UnitNew", name)
    elif command in ("state", "silent", "invalidate"):
        states[name] = words[2]
        if command != "silent":
            emit_state(name, command == "invalidate")
    elif command in ("remove", "vanish"):
        connection.unregister_object(registrations.pop(name))
        if command == "remove":
            emit_manager_signal("UnitRemoved", name)
        del states[name]
    elif command == "unload":
        del states[name]
        unloaded_units.add(name)
    elif command == "invalidate-unloaded":
        emit_state(name, True)
    elif command == "race":
        races[name] = words[2]
    elif command == "stub":
        unloaded_units.add(name)
        register_unit(name)
        emit_manager_signal("UnitNew", name)
    elif command == "slow":
        slow = name
    elif command == "fail-getunit":
        getunit_error = name
    elif command == "release":
        connection.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "ReleaseName",
            GLib.Variant("(s)", (MANAGER_NAME,)), None, Gio.DBusCallFlags.NONE, -1, None,
        )
    print("done " + " ".join(words), flush=True)
    return True


manager_interface = Gio.DBusNodeInfo.new_for_xml(MANAGER_XML).interfaces[0]
connection.register_object(MANAGER_PATH, manager_interface, on_manager_call, None, None)
for unit_name in states:
    register_unit(unit_name)
connection.call_sync(
    "org.freedesktop.DBus", "/org/freedesktop/DBus", "org.freedesktop.DBus", "RequestName",
    GLib.Variant("(su)", (MANAGER_NAME, 0)), None, Gio.DBusCallFlags.NONE, -1, None,
)
GLib.io_add_watch(sys.stdin, GLib.PRIORITY_DEFAULT, GLib.IOCondition.IN, on_stdin_line)
print("ready", flush=True)
GLib.MainLoop().run()
"""


def serve_main_loop(until: Callable[[], bool], timeout_s: float = REPLY_TIMEOUT_S) -> None:
    """Run the default main context, where the watch's signals and timers arrive, until ``until`` holds."""
    from gi.repository import GLib

    context = GLib.MainContext.default()
    deadline = time.monotonic() + timeout_s
    while not until() and time.monotonic() < deadline:
        context.iteration(False)
        time.sleep(0.01)


def start_fake_systemd(bus_address: str, *units: str) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [sys.executable, "-c", FAKE_SYSTEMD_SCRIPT, bus_address, *units],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    assert read_line_within(process.stdout, PROCESS_START_TIMEOUT_S) == READY_LINE
    return process


def send_command(fake_systemd: subprocess.Popen[str], line: str) -> None:
    """Send one stdin line and wait until the fake has acted on it (it prints ``done <line>``)."""
    assert fake_systemd.stdin is not None
    fake_systemd.stdin.write(line + "\n")
    fake_systemd.stdin.flush()
    # The fake prints nothing else, so each reply is the only line in flight (select cannot see a buffered second one).
    assert read_line_within(fake_systemd.stdout, REPLY_TIMEOUT_S) == f"done {line}"


@pytest.fixture
def fake_systemd_factory(private_bus_address: str) -> Iterator[Callable[..., subprocess.Popen[str]]]:
    processes: list[subprocess.Popen[str]] = []

    def start(*units: str) -> subprocess.Popen[str]:
        process = start_fake_systemd(private_bus_address, *units)
        processes.append(process)
        return process

    yield start
    for process in processes:
        assert process.stdin is not None
        process.stdin.close()
        stop_process(process)


class Reports:
    """What a watch reported, in order."""

    def __init__(self) -> None:
        self.session_states: list[str] = []
        self.transcription_count = 0

    def on_session_state(self, state: str) -> None:
        self.session_states.append(state)

    def on_transcriptions(self) -> None:
        self.transcription_count += 1


@pytest.fixture
def reports() -> Reports:
    return Reports()


@pytest.fixture
def make_watch(private_bus_address: str, reports: Reports) -> Iterator[Callable[..., UnitWatch]]:
    watches: list[UnitWatch] = []

    def make(**options: object) -> UnitWatch:
        options.setdefault("bus_address", private_bus_address)
        watch = UnitWatch(reports.on_session_state, reports.on_transcriptions, **options)  # type: ignore[arg-type]
        watches.append(watch)
        return watch

    yield make
    for watch in watches:
        watch.stop()


def test_start_reads_the_session_state_now(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch]
) -> None:
    fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    assert make_watch().start() == "active"


def test_start_without_a_session_unit_says_inactive(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch]
) -> None:
    fake_systemd_factory()
    assert make_watch().start() == "inactive"


def test_a_new_session_unit_and_its_state_changes_are_reported(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory()
    make_watch().start()
    send_command(fake_systemd, f"new {SESSION_UNIT_NAME} activating")
    serve_main_loop(lambda: reports.session_states == ["activating"])
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} active")
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} deactivating")
    serve_main_loop(lambda: len(reports.session_states) == 3)
    assert reports.session_states == ["activating", "active", "deactivating"]


def test_a_removed_session_unit_is_reported_inactive(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    assert make_watch().start() == "active"
    send_command(fake_systemd, f"remove {SESSION_UNIT_NAME}")
    serve_main_loop(lambda: reports.session_states == ["inactive"])
    assert reports.session_states == ["inactive"]


def test_a_missed_signal_is_caught_by_the_recheck(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch(recheck_interval_s=1).start()
    send_command(fake_systemd, f"silent {SESSION_UNIT_NAME} inactive")
    serve_main_loop(lambda: "inactive" in reports.session_states)
    assert "inactive" in reports.session_states


def test_transcription_units_are_reported(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory()
    make_watch().start()
    send_command(fake_systemd, f"new {UNRELATED_UNIT_NAME} active")
    serve_main_loop(lambda: False, QUIET_PERIOD_S)
    assert reports.transcription_count == 0
    send_command(fake_systemd, f"new {TRANSCRIPTION_UNIT_NAME} active")
    serve_main_loop(lambda: reports.transcription_count == 1)
    send_command(fake_systemd, f"remove {TRANSCRIPTION_UNIT_NAME}")
    serve_main_loop(lambda: reports.transcription_count == 2)
    assert reports.transcription_count == 2


def test_an_unreachable_bus_says_inactive_without_raising(make_watch: Callable[..., UnitWatch]) -> None:
    watch = make_watch(bus_address=NO_SYSTEMD_BUS_ADDRESS)
    assert watch.start() == "inactive"


def test_the_recheck_delivers_an_unchanged_state_again(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch(recheck_interval_s=1).start()
    serve_main_loop(lambda: len(reports.session_states) >= 2, 4)
    assert reports.session_states[:2] == ["active", "active"]
    assert reports.transcription_count >= 2


def test_an_invalidated_state_is_read_with_get(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch().start()
    send_command(fake_systemd, f"invalidate {SESSION_UNIT_NAME} deactivating")
    serve_main_loop(lambda: reports.session_states == ["deactivating"])
    assert reports.session_states == ["deactivating"]


def test_a_unit_that_comes_back_is_followed_again(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch().start()
    send_command(fake_systemd, f"remove {SESSION_UNIT_NAME}")
    serve_main_loop(lambda: reports.session_states == ["inactive"])
    send_command(fake_systemd, f"new {SESSION_UNIT_NAME} activating")
    serve_main_loop(lambda: len(reports.session_states) == 2)
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} active")
    serve_main_loop(lambda: len(reports.session_states) == 3)
    assert reports.session_states == ["inactive", "activating", "active"]


def test_stop_stops_every_report(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    watch = make_watch(recheck_interval_s=1)
    watch.start()
    watch.stop()
    serve_main_loop(lambda: False, QUIET_PERIOD_S)  # the fake sees Unsubscribe, so it sends no signals below
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} inactive")
    send_command(fake_systemd, f"new {TRANSCRIPTION_UNIT_NAME} active")
    serve_main_loop(lambda: False, 1.5)  # longer than the recheck interval
    assert reports.session_states == []
    assert reports.transcription_count == 0


@pytest.fixture
def short_call_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unit_watch, "CALL_TIMEOUT_MS", TEST_CALL_TIMEOUT_MS)


def test_loading_a_stub_gives_a_bounded_number_of_reports(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    # Real systemd answers Get on an unloaded unit's path by loading a stub, which sends UnitNew again.
    fake_systemd = fake_systemd_factory()
    make_watch().start()
    send_command(fake_systemd, f"stub {SESSION_UNIT_NAME}")
    serve_main_loop(lambda: False, 1.5)
    assert 1 <= len(reports.session_states) <= 4
    assert set(reports.session_states) == {"inactive"}


def test_an_invalidated_state_of_an_unloaded_unit_is_read_through_getunit(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    # A Get on the unloaded unit's path would load a stub, and that sends UnitNew and UnitRemoved: three reports.
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch().start()
    send_command(fake_systemd, f"unload {SESSION_UNIT_NAME}")
    send_command(fake_systemd, f"invalidate-unloaded {SESSION_UNIT_NAME}")
    serve_main_loop(lambda: False, 1.0)
    assert reports.session_states == ["inactive"]


def test_a_missed_removal_is_healed_by_the_recheck(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch(recheck_interval_s=1).start()
    send_command(fake_systemd, f"vanish {SESSION_UNIT_NAME}")
    serve_main_loop(lambda: "inactive" in reports.session_states)
    assert "inactive" in reports.session_states


def test_an_unanswered_getunit_reports_nothing_and_keeps_following(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    short_call_timeout: None,
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch().start()
    send_command(fake_systemd, "slow getunit")
    send_command(fake_systemd, f"invalidate {SESSION_UNIT_NAME} active")  # a read that GetUnit cannot answer in time
    serve_main_loop(lambda: False, 1.0)
    assert reports.session_states == []
    send_command(fake_systemd, "slow none")
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} deactivating")
    serve_main_loop(lambda: "deactivating" in reports.session_states)
    assert reports.session_states == ["deactivating"]


def test_an_unanswered_get_reports_nothing_and_keeps_following(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    short_call_timeout: None,
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch().start()
    send_command(fake_systemd, "slow get")
    send_command(fake_systemd, f"invalidate {SESSION_UNIT_NAME} active")
    serve_main_loop(lambda: False, 1.0)
    assert reports.session_states == []
    send_command(fake_systemd, "slow none")
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} deactivating")
    serve_main_loop(lambda: "deactivating" in reports.session_states)
    assert reports.session_states == ["deactivating"]


def test_start_with_a_manager_that_does_not_answer_returns_a_present_state(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    short_call_timeout: None,
) -> None:
    fake_systemd_factory(f"{SESSION_UNIT_NAME}=active", "slow=getunit")
    assert make_watch().start() == STATE_WHEN_UNKNOWN_AT_START


def test_no_manager_on_the_bus_says_inactive_at_start_and_unknown_on_a_recheck(
    private_bus_address: str,
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    two_unknown_reads_are_enough: None,
) -> None:
    # Only the first read takes a missing manager for no session; a recheck takes it for one that re-executes.
    assert make_watch(recheck_interval_s=1).start() == "inactive"
    serve_main_loop(lambda: reports.transcription_count == 1, 3)
    assert reports.session_states == []
    serve_main_loop(lambda: reports.transcription_count == 2, 3)
    assert reports.session_states == ["inactive"]  # the cap


def test_the_cap_is_warned_about_once_while_systemd_stays_away(
    private_bus_address: str,
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    two_unknown_reads_are_enough: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("WARNING", logger="duotape.unit_watch")
    make_watch(recheck_interval_s=1).start()
    serve_main_loop(lambda: reports.transcription_count == 3, 5)  # the cap, then one more unknown read
    assert reports.session_states == ["inactive", "inactive"]
    cap_warnings = [record for record in caplog.records if "rechecks in a row" in record.getMessage()]
    assert len(cap_warnings) == 1


def test_a_second_subscribe_on_the_connection_counts_as_success(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    private_bus_address: str,
) -> None:
    fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    watch = make_watch()
    assert watch.start() == "active"
    # An earlier Subscribe that timed out on the client was still processed: systemd now answers AlreadySubscribed.
    # (start() subscribed already, so the fake answers AlreadySubscribed to the next Subscribe.)
    assert watch._subscribe_to_manager() is unit_watch._SubscribeOutcome.SUBSCRIBED  # noqa: SLF001


def test_systemd_appearing_after_start_is_followed(
    private_bus_address: str,
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
) -> None:
    assert make_watch(recheck_interval_s=1).start() == "inactive"
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    serve_main_loop(lambda: "active" in reports.session_states, 4)
    assert "active" in reports.session_states
    send_command(fake_systemd, f"remove {SESSION_UNIT_NAME}")
    serve_main_loop(lambda: reports.session_states[-1] == "inactive", 3)
    assert reports.session_states[-1] == "inactive"


def test_a_raising_report_does_not_end_the_recheck(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], private_bus_address: str
) -> None:
    fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    delivered_states: list[str] = []

    def on_session_state(state: str) -> None:
        delivered_states.append(state)
        if len(delivered_states) == 1:
            raise RuntimeError("the resident's handler failed")

    watch = UnitWatch(on_session_state, lambda: None, bus_address=private_bus_address, recheck_interval_s=1)
    try:
        watch.start()
        serve_main_loop(lambda: len(delivered_states) >= 2, 4)
        assert len(delivered_states) >= 2
    finally:
        watch.stop()


def test_stop_holds_while_another_client_stays_subscribed(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    private_bus_address: str,
) -> None:
    from duotape.session_bus import connect, load_gio

    gio, glib = load_gio()
    other_client = connect(gio, private_bus_address)
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    other_client.call_sync(
        "org.freedesktop.systemd1", "/org/freedesktop/systemd1", "org.freedesktop.systemd1.Manager", "Subscribe",
        None, None, gio.DBusCallFlags.NONE, 3000, None,
    )  # fmt: skip
    watch = make_watch(recheck_interval_s=1)
    watch.start()
    watch.stop()
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} inactive")
    send_command(fake_systemd, f"new {TRANSCRIPTION_UNIT_NAME} active")
    serve_main_loop(lambda: False, 1.5)
    assert reports.session_states == []
    assert reports.transcription_count == 0
    other_client.close_sync(None)


def test_a_recheck_never_reports_a_state_older_than_a_signal_it_has_seen(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], reports: Reports
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch(recheck_interval_s=1).start()
    send_command(fake_systemd, f"race {SESSION_UNIT_NAME} deactivating")  # changes right after the recheck's read
    serve_main_loop(lambda: "deactivating" in reports.session_states, 3)
    serve_main_loop(lambda: False, 0.6)  # shorter than the interval, so no later recheck can mend an old report
    assert reports.session_states[-1] == "deactivating"


@pytest.fixture
def two_unknown_reads_are_enough(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(unit_watch, "UNKNOWN_READS_BEFORE_INACTIVE", 2)


def test_a_manager_that_never_answers_ends_as_inactive(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    short_call_timeout: None,
    two_unknown_reads_are_enough: None,
) -> None:
    fake_systemd_factory(f"{SESSION_UNIT_NAME}=active", "slow=getunit")
    assert make_watch(recheck_interval_s=1).start() == STATE_WHEN_UNKNOWN_AT_START
    serve_main_loop(lambda: reports.transcription_count == 1, 3)
    assert reports.session_states == []  # one unknown recheck is still only unknown
    serve_main_loop(lambda: reports.transcription_count == 2, 3)
    assert reports.session_states == ["inactive"]


def test_a_good_read_resets_the_count_of_unknown_reads(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    short_call_timeout: None,
    two_unknown_reads_are_enough: None,
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    make_watch(recheck_interval_s=1).start()
    send_command(fake_systemd, "slow getunit")
    serve_main_loop(lambda: reports.transcription_count == 1, 3)  # the first unknown read
    send_command(fake_systemd, "slow none")
    serve_main_loop(lambda: "active" in reports.session_states, 3)  # a good one
    send_command(fake_systemd, "slow getunit")
    transcription_count_before = reports.transcription_count
    serve_main_loop(lambda: reports.transcription_count > transcription_count_before, 3)  # the next unknown read
    assert "inactive" not in reports.session_states


def wait_for_one_more_recheck(reports: Reports) -> Callable[[], bool]:
    count_before = reports.transcription_count
    return lambda: reports.transcription_count > count_before


def wait_for_one_more_session_report(reports: Reports) -> Callable[[], bool]:
    count_before = len(reports.session_states)
    return lambda: len(reports.session_states) > count_before


def test_a_signal_that_carries_the_state_resets_the_count_of_unknown_reads(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    two_unknown_reads_are_enough: None,
) -> None:
    # systemd said "active" between two rechecks it did not answer: taken for the cap, the second would show the idle
    # icon beside the recording's own. (A GetUnit that fails at once stands for one that got no answer in time.)
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    assert make_watch(recheck_interval_s=1).start() == "active"
    send_command(fake_systemd, f"fail-getunit {NO_REPLY_ERROR}")
    serve_main_loop(wait_for_one_more_recheck(reports), 3)
    send_command(fake_systemd, f"state {SESSION_UNIT_NAME} active")
    serve_main_loop(lambda: reports.session_states == ["active"], 3)
    serve_main_loop(wait_for_one_more_recheck(reports), 3)
    assert reports.session_states == ["active"]


def test_a_removal_signal_resets_the_count_of_unknown_reads(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    two_unknown_reads_are_enough: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # UnitRemoved is systemd's answer too: the next unanswered recheck is the first of a new run, not the cap.
    caplog.set_level("WARNING", logger="duotape.unit_watch")
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    assert make_watch(recheck_interval_s=1).start() == "active"
    send_command(fake_systemd, f"fail-getunit {NO_REPLY_ERROR}")
    serve_main_loop(wait_for_one_more_recheck(reports), 3)
    send_command(fake_systemd, f"remove {SESSION_UNIT_NAME}")
    serve_main_loop(lambda: reports.session_states == ["inactive"], 3)
    serve_main_loop(wait_for_one_more_recheck(reports), 3)
    assert reports.session_states == ["inactive"]
    assert not [record for record in caplog.records if "rechecks in a row" in record.getMessage()]


def test_a_trouble_warning_is_logged_once_per_outage(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    short_call_timeout: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # A NoSuchUnit answer is an answer: it ends an outage, so the next trouble warns again.
    fake_systemd = fake_systemd_factory()
    make_watch(recheck_interval_s=1).start()
    caplog.set_level("WARNING", logger="duotape.unit_watch")
    for _ in range(2):
        send_command(fake_systemd, "slow getunit")
        serve_main_loop(wait_for_one_more_recheck(reports), 3)
        send_command(fake_systemd, "slow none")
        serve_main_loop(wait_for_one_more_session_report(reports), 3)
    assert len([record for record in caplog.records if record.levelname == "WARNING"]) == 2


@pytest.mark.parametrize("error", MANAGER_MISSING_ERRORS, ids=lambda error: error.rsplit(".", 1)[-1])
def test_a_recheck_that_finds_no_manager_is_unknown_until_the_cap(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    two_unknown_reads_are_enough: None,
    error: str,
) -> None:
    # A user manager that re-executes (daemon-reexec, an upgrade of systemd) leaves the bus for a moment while the
    # session runs on: taken for "inactive", the resident would show beside the recording's own icon.
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    assert make_watch(recheck_interval_s=1).start() == "active"
    send_command(fake_systemd, f"fail-getunit {error}")
    serve_main_loop(lambda: reports.transcription_count == 1, 3)
    assert reports.session_states == []
    serve_main_loop(lambda: reports.transcription_count == 2, 3)
    assert reports.session_states == ["inactive"]  # the cap: the session is taken as ended


def test_a_manager_that_leaves_the_bus_is_unknown_on_a_recheck(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    two_unknown_reads_are_enough: None,
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    assert make_watch(recheck_interval_s=1).start() == "active"
    send_command(fake_systemd, "release manager")
    serve_main_loop(lambda: reports.transcription_count == 1, 3)
    assert reports.session_states == []
    serve_main_loop(lambda: reports.transcription_count == 2, 3)
    assert reports.session_states == ["inactive"]


def test_a_recheck_that_subscribes_again_and_finds_no_manager_is_unknown(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    short_call_timeout: None,
    two_unknown_reads_are_enough: None,
) -> None:
    # The first Subscribe timed out, so a recheck subscribes again. A manager that re-executes meanwhile is away for a
    # moment while the session runs on: taken for "inactive", the resident would show beside the recording's own icon.
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active", "slow=subscribe")
    assert make_watch(recheck_interval_s=1).start() == STATE_WHEN_UNKNOWN_AT_START
    send_command(fake_systemd, "release manager")
    serve_main_loop(lambda: reports.transcription_count == 1, 3)
    assert reports.session_states == []
    serve_main_loop(lambda: reports.transcription_count == 2, 3)
    assert reports.session_states == ["inactive"]  # the cap: the session is taken as ended


@pytest.mark.parametrize("error", MANAGER_MISSING_ERRORS, ids=lambda error: error.rsplit(".", 1)[-1])
def test_the_first_read_takes_no_manager_as_inactive_at_once(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]], make_watch: Callable[..., UnitWatch], error: str
) -> None:
    fake_systemd_factory(f"{SESSION_UNIT_NAME}=active", f"getunit_error={error}")
    assert make_watch().start() == "inactive"


def test_a_recheck_that_finds_no_unit_still_says_inactive_at_once(
    fake_systemd_factory: Callable[..., subprocess.Popen[str]],
    make_watch: Callable[..., UnitWatch],
    reports: Reports,
    two_unknown_reads_are_enough: None,
) -> None:
    fake_systemd = fake_systemd_factory(f"{SESSION_UNIT_NAME}=active")
    assert make_watch(recheck_interval_s=1).start() == "active"
    send_command(fake_systemd, "fail-getunit org.freedesktop.systemd1.NoSuchUnit")
    serve_main_loop(lambda: reports.transcription_count == 1, 3)
    assert reports.session_states == ["inactive"]
