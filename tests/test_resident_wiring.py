"""The tray app's three parts wired together, as ``resident_runtime.run_resident`` wires them, on a private bus.

The systemd watch (``UnitWatch``) follows the fake user manager of ``test_unit_watch``, the resident (``TrayResident``)
decides from what the watch reports, and its icon (a real ``TrayIcon``) registers with the fake tray watcher of
``test_tray``. ``run_resident`` itself is not run: it connects to the session bus, installs SIGINT and SIGTERM handlers
in the test process and blocks in its own main loop. So ``start_tray_app`` below wires the three the way it does (the
watch reports to the resident, and the resident starts from the watch's first read). It differs in the private bus's
address, the icon folder and first export number of ``test_tray``'s ``make_tray`` (not ``ICONS_DIR`` and the number
taken from the environment), and fakes for the resident's other dependencies. A change inside ``run_resident`` itself
is therefore not caught here.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from duotape.config import Settings
from duotape.package_data import ICON_IDLE
from duotape.tray_menu import MenuItem
from duotape.tray_protocol import RESIDENT_ITEM_ID, SNI_BUS_NAME_PREFIX
from duotape.tray_resident import ResidentDependencies, TrayResident
from duotape.unit_watch import UnitWatch
from fakes import FakeNotifier, FakeScheduler
from private_bus import read_line_within, stop_process
from system_requirements import needs_gi
from test_tray import get_icon_name, get_item_id, has_owner, make_tray, start_watcher, stop_watcher
from test_unit_watch import (
    QUIET_PERIOD_S,
    REPLY_TIMEOUT_S,
    SESSION_UNIT_NAME,
    send_command,
    serve_main_loop,
    start_fake_systemd,
)

pytestmark = [
    pytest.mark.filterwarnings("ignore:'asyncio\\..*' is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:Gio.DBusConnection.register_object is deprecated:DeprecationWarning"),
    pytest.mark.filterwarnings("ignore:GLib.unix_signal_add_full is deprecated"),
    pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed"),
    needs_gi,
]


def icon_bus_name(export_number: int) -> str:
    """Return the bus name the resident's icon takes at its ``export_number``-th show (each show takes a new one)."""
    return f"{SNI_BUS_NAME_PREFIX}-{os.getpid()}-{export_number}"


@dataclass
class TrayApp:
    """The wired tray app, and the fakes it talks to on the private bus."""

    resident: TrayResident
    watch: UnitWatch
    fake_systemd: subprocess.Popen[str]
    tray_watcher: subprocess.Popen[str]


def make_resident(bus_address: str, recordings_dir: Path, trays: list[Any]) -> TrayResident:
    """Return a resident whose icon is a real ``TrayIcon`` on the private bus; its other dependencies are fakes.

    Parameters
    ----------
    bus_address
        The private bus.
    recordings_dir
        The recordings folder the menu names (it need not exist).
    trays
        Each icon the resident builds is appended here, so the test can take it off the bus at the end.
    """

    def make_resident_tray(
        on_menu_item: Callable[[int], None],
        on_host_lost: Callable[[], None],
        on_host_returned: Callable[[], None],
        refresh_menu: Callable[[], Sequence[MenuItem]],
    ) -> Any:
        # As run_resident's make_tray: the resident's item id and its four callbacks.
        tray = make_tray(
            bus_address, RESIDENT_ITEM_ID, on_menu_item, on_host_lost, on_host_returned, refresh_menu=refresh_menu
        )
        trays.append(tray)
        return tray

    return TrayResident(
        ResidentDependencies(
            load_settings=lambda: Settings(recordings_dir=recordings_dir),
            read_status=lambda: None,
            is_obs_set_up=lambda _settings: False,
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
            call_later=FakeScheduler().call_later,
            start_catch_up=lambda: None,
        )
    )


def stop_fake_systemd(process: subprocess.Popen[str]) -> None:
    """Close the fake user manager's standard input, then stop it, as ``test_unit_watch``'s factory does."""
    if process.stdin is not None:
        process.stdin.close()
    stop_process(process)


@pytest.fixture
def start_tray_app(private_bus_address: str, tmp_path: Path) -> Iterator[Callable[..., TrayApp]]:
    """Return a function that starts the fakes, then the tray app wired as ``run_resident`` wires it.

    Its arguments are the units the fake user manager has at the start, as ``name=state``.
    """
    # Each part is recorded as soon as it exists, so that a start that fails half-way still stops what it started.
    fake_systemds: list[subprocess.Popen[str]] = []
    tray_watchers: list[subprocess.Popen[str]] = []
    watches: list[UnitWatch] = []
    trays: list[Any] = []

    def start(*units: str) -> TrayApp:
        fake_systemd = start_fake_systemd(private_bus_address, *units)
        fake_systemds.append(fake_systemd)
        # The desktop's tray watcher runs before the tray app starts.
        tray_watcher = start_watcher(private_bus_address, has_host=True)
        tray_watchers.append(tray_watcher)
        resident = make_resident(private_bus_address, tmp_path / "recordings", trays)
        # The wiring run_resident makes: the watch reports to the resident, which starts from the watch's first read.
        watch = UnitWatch(
            resident.on_session_state, resident.on_transcriptions_changed, bus_address=private_bus_address
        )
        watches.append(watch)
        resident.start(watch.start())
        return TrayApp(resident, watch, fake_systemd, tray_watcher)

    yield start
    for watch in watches:
        watch.stop()
    for tray in trays:
        tray.hide()
    for tray_watcher in tray_watchers:
        stop_watcher(tray_watcher)
    for fake_systemd in fake_systemds:
        stop_fake_systemd(fake_systemd)


@pytest.fixture
def host_connection(private_bus_address: str) -> Iterator[Any]:
    """A connection of the test's own, to look at the icon as a tray host would."""
    from gi.repository import Gio

    from duotape.session_bus import connect

    connection = connect(Gio, private_bus_address)
    yield connection
    connection.close_sync(None)


def wait_until_the_icon_is_off_the_bus(host_connection: Any, bus_name: str) -> None:
    """Serve the main loop, where the watch's signals arrive, until the icon's bus name has no owner (or time is up)."""
    serve_main_loop(lambda: not has_owner(host_connection, bus_name))
    assert not has_owner(host_connection, bus_name)


def test_without_a_session_unit_the_idle_icon_is_registered(
    start_tray_app: Callable[..., TrayApp], host_connection: Any
) -> None:
    app = start_tray_app()
    first_name = icon_bus_name(1)
    assert read_line_within(app.tray_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {first_name}"
    assert get_item_id(host_connection, first_name) == RESIDENT_ITEM_ID
    assert get_icon_name(host_connection, first_name) == ICON_IDLE


def test_a_tray_app_started_during_a_session_registers_no_icon(
    start_tray_app: Callable[..., TrayApp], host_connection: Any
) -> None:
    app = start_tray_app(f"{SESSION_UNIT_NAME}=active")
    serve_main_loop(lambda: False, QUIET_PERIOD_S)
    assert read_line_within(app.tray_watcher.stdout, QUIET_PERIOD_S) == ""
    assert not has_owner(host_connection, icon_bus_name(1))


def test_a_session_unit_that_becomes_active_takes_the_icon_off_the_bus(
    start_tray_app: Callable[..., TrayApp], host_connection: Any
) -> None:
    app = start_tray_app()
    first_name = icon_bus_name(1)
    assert read_line_within(app.tray_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {first_name}"
    send_command(app.fake_systemd, f"new {SESSION_UNIT_NAME} activating")
    wait_until_the_icon_is_off_the_bus(host_connection, first_name)
    send_command(app.fake_systemd, f"state {SESSION_UNIT_NAME} active")
    serve_main_loop(lambda: False, QUIET_PERIOD_S)
    assert read_line_within(app.tray_watcher.stdout, QUIET_PERIOD_S) == ""  # still hidden: nothing registered again
    assert not has_owner(host_connection, icon_bus_name(2))


def test_the_icon_comes_back_under_a_new_name_when_the_session_unit_goes_away(
    start_tray_app: Callable[..., TrayApp], host_connection: Any
) -> None:
    app = start_tray_app()
    first_name = icon_bus_name(1)
    assert read_line_within(app.tray_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {first_name}"
    send_command(app.fake_systemd, f"new {SESSION_UNIT_NAME} active")
    wait_until_the_icon_is_off_the_bus(host_connection, first_name)
    send_command(app.fake_systemd, f"state {SESSION_UNIT_NAME} deactivating")
    send_command(app.fake_systemd, f"remove {SESSION_UNIT_NAME}")
    second_name = icon_bus_name(2)  # a host remembers a name it saw leave, so each show takes a new one
    serve_main_loop(lambda: has_owner(host_connection, second_name))
    assert read_line_within(app.tray_watcher.stdout, REPLY_TIMEOUT_S) == f"registered {second_name}"
    assert get_icon_name(host_connection, second_name) == ICON_IDLE
