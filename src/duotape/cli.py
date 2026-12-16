"""The ``duotape`` command line: the toggle, start/stop, status, transcription, setup, and the internal unit entries."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Callable
from typing import NoReturn

from duotape.cli_dependencies import CliDependencies, production_cli_dependencies
from duotape.cli_parser import build_parser
from duotape.config import DEFAULT_CONFIG_TEMPLATE, ConfigError, Settings
from duotape.fs_utils import PRIVATE_UMASK
from duotape.launcher_location import LauncherNotFoundError, launcher_path
from duotape.listening_copy_command import command_listening_copy
from duotape.notifications import OneOffNotifier, Urgency, notify_once
from duotape.package_data import ICON_WARNING
from duotape.recording_commands import command_start, command_stop, command_toggle
from duotape.runtime_paths import RuntimeDirError
from duotape.session_request import SessionRequestError, take_session_title
from duotape.session_wait import DISCARD_INTERRUPTED_MESSAGE, INTERRUPTED_EXIT_CODE, USAGE_EXIT_CODE
from duotape.status_command import command_status
from duotape.systemd_units import SESSION_UNIT, UnitError
from duotape.transcribe_command import command_transcribe
from duotape.tray_command import launch_tray

LOGGER = logging.getLogger("duotape")
# The commands that run as units, whose output goes to the journal, where INFO lines help. Every other command's
# output is a terminal, where only warnings and errors belong.
COMMANDS_THAT_LOG_AT_INFO = frozenset({"_session", "_after-session", "_listening-copy", "_tray", "_catch-up"})
# The commands the desktop runs (a shortcut key or a unit), where nobody reads stderr: an error becomes a notification.
# They answer a different question from COMMANDS_THAT_LOG_AT_INFO, but `_listening-copy` belongs in both. The
# catch-up of missed work runs as a unit too, but shows nothing of its own, its errors included.
DESKTOP_COMMANDS = ("toggle", "start", "stop", "tray", "_tray", "_session", "_after-session", "_listening-copy")
# The session's supervisor handles SIGINT itself: it is how its unit is stopped, and its handler is the first thing
# `run` installs, so no KeyboardInterrupt reaches `main` once it runs. One that arrives earlier (while the command
# starts up) is not an interruption to report: it is logged and ends the process quietly with INTERRUPTED_EXIT_CODE,
# which `run_and_exit` turns into a death by the signal: systemd counts that as a clean stop, an exit code of 130 as
# a failure.
COMMANDS_THAT_HANDLE_SIGINT_THEMSELVES = frozenset({"_session"})
TRANSCRIPTION_INTERRUPTED_MESSAGE = "transcription interrupted; no transcript was written"
STOP_WAIT_INTERRUPTED_MESSAGE = "stopped waiting; the recording is still being saved; see 'duotape status'"
INTERRUPTED_MESSAGE = "interrupted"
STOPPED_BEFORE_SUPERVISOR_MESSAGE = "stopped before the supervisor started"
# `duotape transcribe` takes a recording or a job, never both or neither.
TRANSCRIBE_NEEDS_A_RECORDING_MESSAGE = "transcribe needs a recording"
# The summary of the notification a desktop command's error becomes.
COMMAND_FAILED_SUMMARY = "duotape could not do that"


def command_tray(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Start the tray resident and say where duotape is (the code is in ``tray_command.py``)."""
    return launch_tray(dependencies)


def command_resident(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Run the tray resident, the process of the ``duotape-tray`` unit; the code that needs PyGObject loads here."""
    from duotape.resident_runtime import run_resident

    return run_resident(None, dependencies.paths, dependencies.find_launcher())


def command_discard(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Discard the running recording after a confirmation (the code is loaded only when this runs)."""
    from duotape.discard_command import run_discard

    return run_discard(arguments, dependencies)


def command_catch_up(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Start again the transcripts and listening copies cut short, the catch-up unit's command (``catch_up.py``).

    It shows nothing of its own; what it does and why goes to the journal.

    Parameters
    ----------
    arguments
        The parsed command line (``_catch-up`` takes no arguments).
    dependencies
        The config, the session unit's state, the runtime folder, the launcher and the environment the jobs it
        starts are given.

    Returns
    -------
    int
        The catch-up's exit code.
    """
    from duotape import catch_up

    catch_up_dependencies = catch_up.production_catch_up_dependencies(
        dependencies.paths,
        dependencies.find_launcher(),
        dependencies.environment,
        load_settings=dependencies.load_settings,
        read_session_state=lambda: dependencies.unit_state(SESSION_UNIT),
    )
    return catch_up.run_catch_up(catch_up_dependencies)


def command_doctor(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Report on everything duotape needs, without changing anything.

    A config file that cannot be loaded is the first line of the report, and the checks go on with the defaults.
    """
    from duotape.doctor import run_doctor

    try:
        settings = dependencies.load_settings()
    except ConfigError as err:
        return run_doctor(Settings(), config_problem=str(err))
    return run_doctor(settings)


def command_setup_obs(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Create the OBS Meeting profile and collection."""
    from duotape.obs_setup import run_setup

    return run_setup(dependencies.load_settings())


def command_session(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Run the session supervisor (inside the ``duotape-session`` unit)."""
    from duotape.session import SessionSupervisor
    from duotape.session_dependencies import SessionRequest
    from duotape.session_runtime import production_dependencies

    settings = dependencies.load_settings()
    title = take_session_title(dependencies.paths) or settings.default_title
    request = SessionRequest(
        mode=arguments.mode, language=arguments.language, title=title, transcribe=not arguments.no_transcribe
    )
    session_dependencies = production_dependencies(settings, dependencies.paths, dependencies.find_launcher())
    return SessionSupervisor(request, settings, dependencies.paths, session_dependencies).run()


def command_after_session(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Report an unclean end (the session unit's ``ExecStopPost``), collect its video, and close OBS.

    It reads no settings, so it runs whatever state the config file is in.
    """
    from duotape.after_session import run_after_session
    from duotape.crash_recovery import CrashedVideo

    crashed_video = CrashedVideo(
        dependencies.paths,
        close_obs=dependencies.close_leftover_obs,
        sleep=dependencies.sleep,
        wall_clock=dependencies.wall_clock,
    )
    return run_after_session(
        dependencies.paths,
        environment=dependencies.environment,
        notify=dependencies.notify,
        crashed_video=crashed_video,
    )


def command_install_desktop(arguments: argparse.Namespace) -> int:
    """Add the launcher entry, the icons and, when there is none, the default config, for this user."""
    from duotape.desktop_install import DesktopInstallError, install_desktop

    try:
        install_desktop(launcher_path())
    except (DesktopInstallError, LauncherNotFoundError) as err:
        print(f"duotape: {err}", file=sys.stderr)
        return 1
    return 0


def command_uninstall_desktop(arguments: argparse.Namespace) -> int:
    """Remove the desktop integration; exit 1 when something asked for was kept (the reason is on stderr)."""
    from duotape.desktop_uninstall import uninstall_desktop

    is_complete = uninstall_desktop(
        purge_config=arguments.purge_config, remove_obs_profile=arguments.remove_obs_profile
    )
    return 0 if is_complete else 1


def command_gnome_shortcut(arguments: argparse.Namespace) -> int:
    """Run the GNOME shortcut helper; ``install`` gives it the launcher of this installation."""
    from duotape.desktop_install import run_gnome_shortcut

    helper_arguments = [arguments.action]
    if arguments.action == "install":
        try:
            helper_arguments += ["--launcher", str(launcher_path())]
        except LauncherNotFoundError as err:
            print(f"duotape: {err}", file=sys.stderr)
            return 1
    if arguments.binding:
        helper_arguments += ["--binding", arguments.binding]
    return run_gnome_shortcut(helper_arguments)


# They run before the CLI's dependencies are built, so they need no login session, create no runtime folder and send
# no notification: an installer may run over ssh, and reports its errors on stderr.
SETUP_COMMAND_HANDLERS: dict[str, Callable[[argparse.Namespace], int]] = {
    "install-desktop": command_install_desktop,
    "uninstall-desktop": command_uninstall_desktop,
    "gnome-shortcut": command_gnome_shortcut,
}


COMMAND_HANDLERS: dict[str, Callable[[argparse.Namespace, CliDependencies], int]] = {
    "toggle": command_toggle,
    "start": command_start,
    "stop": command_stop,
    "discard": command_discard,
    "status": command_status,
    "transcribe": command_transcribe,
    "doctor": command_doctor,
    "setup-obs": command_setup_obs,
    "tray": command_tray,
    "_tray": command_resident,
    "_session": command_session,
    "_after-session": command_after_session,
    "_listening-copy": command_listening_copy,
    "_catch-up": command_catch_up,
}


def log_level_for(arguments: argparse.Namespace) -> int:
    """Return the logging level for the parsed command: INFO for what runs as a unit, WARNING on a terminal.

    Parameters
    ----------
    arguments
        The parsed command line.

    Returns
    -------
    int
        ``logging.INFO`` for the unit commands and ``transcribe --job``, else ``logging.WARNING``.
    """
    is_transcription_unit = arguments.command == "transcribe" and arguments.job is not None
    if arguments.command in COMMANDS_THAT_LOG_AT_INFO or is_transcription_unit:
        return logging.INFO
    return logging.WARNING


def notifies_on_error(arguments: argparse.Namespace) -> bool:
    """Tell whether an error should also reach the desktop as a notification.

    Parameters
    ----------
    arguments
        The parsed command line.

    Returns
    -------
    bool
        True for the commands the desktop runs, and for any command given ``--notify``.
    """
    return arguments.command in DESKTOP_COMMANDS or getattr(arguments, "notify", False)


def interruption_message(arguments: argparse.Namespace) -> str:
    """Return what the terminal is told when a Ctrl-C ends a command.

    Parameters
    ----------
    arguments
        The parsed command line.

    Returns
    -------
    str
        What was left undone, for ``transcribe`` and ``stop --wait``; else a plain "interrupted".
    """
    if arguments.command == "transcribe":
        # Nothing is left behind: the work folder goes as the interruption leaves transcribe_recording,
        # subprocess.run kills the whisper.cpp child, and the transcript is written atomically or not at all.
        return TRANSCRIPTION_INTERRUPTED_MESSAGE
    if arguments.command == "stop" and arguments.wait:
        # The stop was queued before the wait began, so the session saves whether or not anyone waits for it.
        return STOP_WAIT_INTERRUPTED_MESSAGE
    if arguments.command == "discard":
        # ``run_discard`` answers every Ctrl-C itself; one that reaches here must claim neither outcome.
        return DISCARD_INTERRUPTED_MESSAGE
    return INTERRUPTED_MESSAGE


def main(argv: list[str] | None = None, dependencies: CliDependencies | None = None) -> int:
    """Run the command line and return the process exit code (``INTERRUPTED_EXIT_CODE`` after a Ctrl-C)."""
    os.umask(PRIVATE_UMASK)
    parser = build_parser()
    arguments = parser.parse_args(argv)
    logging.basicConfig(level=log_level_for(arguments), format="%(levelname)s %(name)s: %(message)s")
    if arguments.print_default_config:
        print(DEFAULT_CONFIG_TEMPLATE, end="")
        return 0
    if arguments.command is None:
        parser.print_help()
        return USAGE_EXIT_CODE
    if arguments.command == "transcribe" and (arguments.recording is None) == (arguments.job is None):
        parser.error(TRANSCRIBE_NEEDS_A_RECORDING_MESSAGE)
    if arguments.command in SETUP_COMMAND_HANDLERS:
        return SETUP_COMMAND_HANDLERS[arguments.command](arguments)
    # Until the dependencies exist (building them can fail), an error is reported straight through notify_once.
    notify: OneOffNotifier = notify_once
    try:
        cli_dependencies = dependencies or production_cli_dependencies()
        notify = cli_dependencies.notify
        return COMMAND_HANDLERS[arguments.command](arguments, cli_dependencies)
    except (ConfigError, LauncherNotFoundError, RuntimeDirError, SessionRequestError, UnitError) as err:
        print(f"duotape: {err}", file=sys.stderr)
        if notifies_on_error(arguments):
            notify(COMMAND_FAILED_SUMMARY, str(err), Urgency.CRITICAL, icon=ICON_WARNING)
        return 1
    except KeyboardInterrupt:
        if arguments.command in COMMANDS_THAT_HANDLE_SIGINT_THEMSELVES:
            LOGGER.info(STOPPED_BEFORE_SUPERVISOR_MESSAGE)
            return INTERRUPTED_EXIT_CODE
        print(f"duotape: {interruption_message(arguments)}", file=sys.stderr)
        return INTERRUPTED_EXIT_CODE


def run_and_exit(run_command_line: Callable[[], int] = main, kill: Callable[[int, int], None] = os.kill) -> NoReturn:
    """Run the command line and end the process with its outcome: the entry point of the installed command.

    After a Ctrl-C the process ends by SIGINT, as a program that does not catch it would, rather than exiting with
    ``INTERRUPTED_EXIT_CODE``. bash tells the two apart: after an exit code of 130 it goes on to the next command of
    a loop, after a death by SIGINT it stops the loop.

    Parameters
    ----------
    run_command_line
        Runs the command line and returns its exit code: ``main``, or a stand-in in tests.
    kill
        Sends a signal to a process: ``os.kill``, or a stand-in in tests.

    Raises
    ------
    SystemExit
        With the exit code, unless the SIGINT ended the process first.
    """
    exit_code = run_command_line()
    if exit_code == INTERRUPTED_EXIT_CODE:
        _end_by_sigint(kill)
    sys.exit(exit_code)


def _end_by_sigint(kill: Callable[[int, int], None]) -> None:
    """End this process by SIGINT once what it printed is written out; return only if the signal is blocked."""
    # A death by signal skips the interpreter's own flush, so a line still buffered for a pipe would be lost.
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError):  # the reader has gone, and nothing more can reach it
            stream.flush()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    kill(os.getpid(), signal.SIGINT)
