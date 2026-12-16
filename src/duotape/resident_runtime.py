"""The tray resident's runtime: the production dependencies, the GLib main loop and the stop signals.

PyGObject is imported only inside ``run_resident``; the pieces above it are plain Python and run under tests without
it. The resident's decisions live in ``tray_resident``; this module only wires them to the real world.
"""

from __future__ import annotations

import logging
import os
import signal
import subprocess
from collections.abc import Callable, Mapping, MutableMapping, Sequence
from pathlib import Path
from typing import Any

import duotape
from duotape.catch_up_unit import build_catch_up_run_command
from duotape.config import AUDIO_MODE, VIDEO_MODE
from duotape.glib_signals import add_unix_signal_source
from duotape.package_data import ICONS_DIR
from duotape.runtime_paths import RuntimePaths
from duotape.tray_menu import MenuItem
from duotape.tray_protocol import FIRST_EXPORT_NUMBER, MILLISECONDS_PER_SECOND, RESIDENT_ITEM_ID

LOGGER = logging.getLogger(__name__)

# Every process in the resident's unit is killed when the resident exits, so a quit waits this long for a
# ``duotape start`` it launched to hand its session over to systemd, and for the ``systemd-run`` that starts the
# catch-up of missed work in its own unit.
START_CHILD_WAIT_S = 30
# What the journal calls each command the resident runs.
START_COMMAND_NAME = "start"
CATCH_UP_COMMAND_NAME = "catch-up"
# ``os.execv`` keeps the pid, so the new process would reuse the bus name of the old icon; the old process leaves the
# number its next export would take here.
NEXT_EXPORT_NUMBER_VARIABLE = "DUOTAPE_TRAY_NEXT_EXPORT_NUMBER"
RE_EXECUTE_COMMAND = "_tray"
START_FLAG_BY_MODE = {AUDIO_MODE: "--audio-only", VIDEO_MODE: "--video"}
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM)

Fingerprint = tuple[int, int]
# What the fingerprint is while the launcher exists but the package file cannot be read (an upgrade that moved the
# package): a change, not an uninstall. Inode 0 is never a real one, so it never equals a real fingerprint.
PACKAGE_FILE_MISSING_FINGERPRINT: Fingerprint = (0, 0)
CallLater = Callable[[float, Callable[[], None]], Any]


def make_call_later(timeout_add: Callable[[int, Callable[[], bool]], Any]) -> CallLater:
    """Return ``call_later(delay_s, callback)`` on top of ``GLib.timeout_add``, running the callback once.

    Parameters
    ----------
    timeout_add
        ``GLib.timeout_add`` (without its priority), taking milliseconds and a function that returns whether to repeat.
    """

    def call_later(delay_s: float, callback: Callable[[], None]) -> Any:
        """Run ``callback`` once, ``delay_s`` seconds from now; return the GLib source id (there is no cancel)."""

        def run_once() -> bool:
            """Run the callback and tell GLib not to repeat."""
            callback()
            return False  # GLib drops the source

        return timeout_add(round(delay_s * MILLISECONDS_PER_SECOND), run_once)

    return call_later


def _stat_or_none(path: Path) -> os.stat_result | None:
    """Return ``path``'s stat, or None when it does not exist; other errors raise ``OSError``."""
    try:
        return path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None


def make_installation_fingerprint_reader(package_file: Path, launcher: Path) -> Callable[[], Fingerprint | None]:
    """Return a reader of the installation's fingerprint: the package file's inode and modification time.

    The reader returns None only when the launcher is gone: uninstalled, or for a moment during an upgrade, which the
    resident tells apart by reading again (``TrayResident.confirm_launcher_gone``). A launcher that exists beside a
    package file that cannot be read gives ``PACKAGE_FILE_MISSING_FINGERPRINT``: an upgrade that moved the package must
    make the resident re-execute, not quit. A stat error other than "not there" keeps the last good fingerprint, and
    before the first good read gives ``PACKAGE_FILE_MISSING_FINGERPRINT`` too, so a passing error is never taken for an
    uninstall.

    Parameters
    ----------
    package_file
        The loaded ``duotape/__init__.py``.
    launcher
        The launcher the resident re-executes.
    """
    last_fingerprint: Fingerprint = PACKAGE_FILE_MISSING_FINGERPRINT

    def read() -> Fingerprint | None:
        """Return the fingerprint now: None when the launcher is gone, else as the factory's docstring says."""
        nonlocal last_fingerprint
        try:
            launcher_stat = _stat_or_none(launcher)
            package_stat = _stat_or_none(package_file)
        except OSError as err:
            LOGGER.warning("cannot look at the installation: %s", err)
            return last_fingerprint
        if launcher_stat is None:
            return None
        if package_stat is None:
            return PACKAGE_FILE_MISSING_FINGERPRINT
        last_fingerprint = (package_stat.st_ino, package_stat.st_mtime_ns)
        return last_fingerprint

    return read


class QuitCoordinator:
    """Decides when the main loop ends: a quit waits for the resident's children, a stop signal does not.

    The children are the ``duotape start`` of a recording and the ``systemd-run`` that starts the catch-up of missed
    work. Each would be killed with the resident's unit: the no-tray button starts a recording and quits at once,
    while its ``duotape start`` may still be handing its session to systemd. So ``quit`` records its code and ends
    the loop once no child runs, or ``START_CHILD_WAIT_S`` seconds later.

    Parameters
    ----------
    stop_main_loop
        Ends the main loop.
    call_later
        ``call_later(delay_s, callback)``, running the callback once.
    """

    def __init__(self, stop_main_loop: Callable[[], None], call_later: CallLater) -> None:
        self._stop_main_loop = stop_main_loop
        self._call_later = call_later
        self._running_children = 0
        self._is_quit_requested = False
        self._exit_code = 0
        self.has_finished = False

    @property
    def exit_code(self) -> int:
        """The code the process ends with: the first one asked for."""
        return self._exit_code

    def child_started(self) -> None:
        """Count a child that now runs."""
        self._running_children += 1

    def child_exited(self) -> None:
        """Count a child that ended; end the loop if a quit waits for the last one."""
        self._running_children = max(0, self._running_children - 1)
        if self._is_quit_requested and self._running_children == 0:
            self._finish()

    def quit(self, exit_code: int) -> None:
        """End the loop when no child runs; otherwise when the last one ends, or after the wait.

        Parameters
        ----------
        exit_code
            The process's exit code; a quit after an earlier one keeps the first code.
        """
        if self._is_quit_requested or self.has_finished:
            return
        self._is_quit_requested = True
        self._exit_code = exit_code
        if self._running_children == 0:
            self._finish()
            return
        self._call_later(START_CHILD_WAIT_S, self._finish)

    def stop_now(self, exit_code: int) -> None:
        """End the loop at once, for a stop signal; the first code asked for stays."""
        if not self._is_quit_requested and not self.has_finished:
            self._exit_code = exit_code
        self._finish()

    def _finish(self) -> None:
        """End the main loop, once."""
        if self.has_finished:
            return
        self.has_finished = True
        self._stop_main_loop()


def take_first_export_number(environment: MutableMapping[str, str]) -> int:
    """Return the number the first bus name takes, and remove the hand-over variable from ``environment``.

    A missing, garbled or non-positive value means a fresh process: the numbering starts at 1.
    """
    handed_over = environment.pop(NEXT_EXPORT_NUMBER_VARIABLE, "")
    try:
        number = int(handed_over)
    except ValueError:
        return FIRST_EXPORT_NUMBER
    return number if number >= FIRST_EXPORT_NUMBER else FIRST_EXPORT_NUMBER


def start_command(launcher: Path, mode: str) -> list[str]:
    """Return the command that starts a recording in ``mode``, with the mode always explicit."""
    return [str(launcher), "start", START_FLAG_BY_MODE[mode]]


def make_re_execute(
    launcher: Path,
    get_next_export_number: Callable[[], int],
    environment: MutableMapping[str, str],
    execv: Callable[[Path, list[str]], None],
) -> Callable[[], None]:
    """Return ``re_execute``: replace the process with a fresh ``<launcher> _tray``; it returns only if that failed.

    It runs no main loop and closes nothing first: a session event handled now could show the icon during a session.
    The export number the next icon would take is left in ``environment``, because the new process keeps the pid.

    Parameters
    ----------
    launcher
        The launcher to run.
    get_next_export_number
        The number the tray's next export takes.
    environment
        The process's environment (``os.environ``).
    execv
        ``os.execv``.
    """

    def re_execute() -> None:
        """Hand the export number over and exec; on an ``OSError`` log it, drop the number and return."""
        environment[NEXT_EXPORT_NUMBER_VARIABLE] = str(get_next_export_number())
        try:
            execv(launcher, [str(launcher), RE_EXECUTE_COMMAND])
        except OSError as err:
            LOGGER.error("could not re-execute %s: %s", launcher, err)
            environment.pop(NEXT_EXPORT_NUMBER_VARIABLE, None)

    return re_execute


def make_watched_spawn(coordinator: QuitCoordinator, glib: Any) -> Callable[[Sequence[str], str], None]:
    """Return ``spawn(command, command_name)``: run a command without waiting for it, and reap it with a GLib watch.

    The coordinator counts each child while it runs, so a quit waits for it: the child runs in the resident's unit,
    which ends with the resident. A command that cannot run is logged, and nothing is counted.

    Parameters
    ----------
    coordinator
        Told when a child begins and ends, so a quit can wait for it.
    glib
        ``gi.repository.GLib``.
    """
    # The Popen objects stay referenced until their watch fires (an unreferenced running Popen warns when collected).
    running_children: dict[int, subprocess.Popen[bytes]] = {}

    def spawn(command: Sequence[str], command_name: str) -> None:
        """Run ``command`` without waiting for it; ``command_name`` names it in the journal."""
        try:
            child = subprocess.Popen(list(command), stdin=subprocess.DEVNULL)
        except OSError as err:
            LOGGER.error("could not run the %s command: %s", command_name, err)
            return
        running_children[child.pid] = child
        coordinator.child_started()

        def on_child_exit(pid: int, wait_status: int) -> None:
            """Tell the coordinator first (a quit waits on it), then record how the child ended."""
            ended_child = running_children.pop(pid)
            coordinator.child_exited()
            try:
                ended_child.returncode = os.waitstatus_to_exitcode(wait_status)
            except ValueError:  # GLib passes -1 when someone else reaped the child
                LOGGER.info("the %s command ended; exit status unknown", command_name)
                return
            LOGGER.info("the %s command ended with exit code %d", command_name, ended_child.returncode)

        glib.child_watch_add(glib.PRIORITY_DEFAULT, child.pid, on_child_exit)

    return spawn


def make_start_recording(launcher: Path, coordinator: QuitCoordinator, glib: Any) -> Callable[[str], None]:
    """Return ``start_recording(mode)``: run ``<launcher> start`` and reap it with a GLib child watch.

    Parameters
    ----------
    launcher
        The launcher to run.
    coordinator
        Told when a start child begins and ends, so a quit can wait for it.
    glib
        ``gi.repository.GLib``.
    """
    spawn = make_watched_spawn(coordinator, glib)

    def start_recording(mode: str) -> None:
        """Start a recording in ``mode`` without waiting for it."""
        spawn(start_command(launcher, mode), START_COMMAND_NAME)

    return start_recording


def make_start_catch_up(
    launcher: Path, coordinator: QuitCoordinator, glib: Any, environment: Mapping[str, str]
) -> Callable[[], None]:
    """Return ``start_catch_up()``: start the catch-up of missed work in its unit, without waiting for systemd.

    ``systemd-run`` starts the unit; it runs as a child of the resident, reaped by a GLib child watch, so the main loop
    never waits on systemd. A refusal (a catch-up runs already) ends it with a non-zero exit code, which is logged.

    Parameters
    ----------
    launcher
        The launcher the catch-up's unit runs.
    coordinator
        Told when the ``systemd-run`` child begins and ends, so a quit can wait for it.
    glib
        ``gi.repository.GLib``.
    environment
        The resident's environment; the variables a unit is given are passed on.
    """
    spawn = make_watched_spawn(coordinator, glib)

    def start_catch_up() -> None:
        """Run the ``systemd-run`` that starts the catch-up's unit, without waiting for it."""
        spawn(build_catch_up_run_command(launcher, environment), CATCH_UP_COMMAND_NAME)

    return start_catch_up


def run_resident(settings_path: Path | None, paths: RuntimePaths, launcher: Path) -> int:
    """Run the tray resident until it quits or is stopped, and return its exit code.

    Parameters
    ----------
    settings_path
        The config file, or None for the default one.
    paths
        The runtime paths (the status file, the transcription phase files).
    launcher
        The launcher the resident starts recordings with and re-executes itself through.

    Returns
    -------
    int
        0 after a quit or a SIGTERM or SIGINT, so ``Restart=on-failure`` does not restart it.
    """
    from gi.repository import GLib

    from duotape import config, file_manager, file_opener, fs_utils, obs_setup, session_state
    from duotape.notifications import Notifier
    from duotape.transcription_phase import is_process_alive, read_live_phases
    from duotape.tray import TrayIcon
    from duotape.tray_resident import ResidentDependencies, TrayResident
    from duotape.unit_watch import UnitWatch

    main_loop = GLib.MainLoop()
    call_later = make_call_later(GLib.timeout_add)
    coordinator = QuitCoordinator(main_loop.quit, call_later)
    first_export_number = take_first_export_number(os.environ)
    tray_icon: TrayIcon | None = None

    def make_tray(
        on_menu_item: Callable[[int], None],
        on_host_lost: Callable[[], None],
        on_host_returned: Callable[[], None],
        refresh_menu: Callable[[], Sequence[MenuItem]],
    ) -> TrayIcon:
        """Build the resident's icon and keep it, so a re-execute knows its next export number."""
        nonlocal tray_icon
        tray_icon = TrayIcon(
            ICONS_DIR,
            item_id=RESIDENT_ITEM_ID,
            on_menu_item=on_menu_item,
            on_host_lost=on_host_lost,
            on_host_returned=on_host_returned,
            refresh_menu=refresh_menu,
            first_export_number=first_export_number,
        )
        return tray_icon

    def get_next_export_number() -> int:
        """Return the number the icon's next export takes (the first one's, before any icon was built)."""
        return first_export_number if tray_icon is None else tray_icon.next_export_number

    def is_obs_set_up(settings: config.Settings) -> bool:
        """Return whether OBS's Meeting profile and collection are set up for ``settings``."""
        return obs_setup.is_meeting_setup_complete(obs_setup.default_obs_config_dir(), settings)

    dependencies = ResidentDependencies(
        load_settings=lambda: config.load_settings(settings_path),
        read_status=lambda: session_state.read_status(paths.status_file),
        is_obs_set_up=is_obs_set_up,
        make_tray=make_tray,
        notifier=Notifier(),
        start_recording=make_start_recording(launcher, coordinator, GLib),
        open_folder=file_manager.open_folder,
        # A menu click carries no activation token, so the application opens without one.
        open_file=lambda file: file_opener.open_file(file, activation_token=None),
        make_private_folder=fs_utils.ensure_private_dir,
        read_transcriptions=lambda: read_live_phases(paths, is_process_alive),
        installation_fingerprint=make_installation_fingerprint_reader(Path(duotape.__file__), launcher),
        re_execute=make_re_execute(launcher, get_next_export_number, os.environ, os.execv),
        quit=coordinator.quit,
        call_later=call_later,
        start_catch_up=make_start_catch_up(launcher, coordinator, GLib, os.environ),
    )
    resident = TrayResident(dependencies)

    def on_stop_signal() -> bool:
        """End the loop for SIGINT or SIGTERM, with exit code 0."""
        coordinator.stop_now(0)
        # The source stays installed: once GLib removes the last source of a signal it restores the default action.
        return GLib.SOURCE_CONTINUE

    for stop_signal in STOP_SIGNALS:
        add_unix_signal_source(GLib, stop_signal, on_stop_signal)
    watch = UnitWatch(resident.on_session_state, resident.on_transcriptions_changed)
    try:
        # The resident decides visibility from the watch's state alone, read before anything is shown.
        resident.start(watch.start())
        # A quit during the start (and a loop that quit() reached before run()) would otherwise be lost.
        if not coordinator.has_finished:
            main_loop.run()
    finally:
        watch.stop()
    return coordinator.exit_code
