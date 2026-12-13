"""The ``duotape`` command line: the toggle, start/stop, status, transcription, setup, and the internal unit entries."""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import signal
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import NoReturn

from duotape import __version__
from duotape.button_notice import ButtonNotice, NoticeButton, saved_buttons, serve_buttons, transcript_buttons
from duotape.config import (
    AUDIO_MODE,
    DEFAULT_CONFIG_TEMPLATE,
    RECORDING_MODES,
    VIDEO_MODE,
    ConfigError,
    Settings,
    is_language_code,
    load_settings,
)
from duotape.discard import DISCARDED_CLEANLY_MESSAGE, DISCARDED_WITH_PROBLEMS_MESSAGE, DISCARDING_STATUS
from duotape.due_work import DueKind, clear_due_mark, count_attempt
from duotape.fs_utils import PRIVATE_UMASK
from duotape.launcher_location import LauncherNotFoundError, launcher_path
from duotape.listening_copy_job import NO_LISTENING_COPY_SUMMARY, ListeningCopyJob
from duotape.notifications import OneOffNotifier, Urgency, notify_once, notify_replacing
from duotape.package_data import ICON_APP, ICON_WARNING
from duotape.recording_folder import folder_started_at
from duotape.runtime_paths import RuntimeDirError, RuntimePaths, runtime_paths
from duotape.session_bus_checks import read_tray_host_presence
from duotape.session_request import (
    SessionRequestError,
    remove_session_title,
    take_session_title,
    write_session_title,
)
from duotape.session_state import (
    SessionPhase,
    SessionStatus,
    describe_mode,
    describe_recording,
    is_debounced,
    read_status,
    record_toggle,
    request_stop_without_transcription,
    toggle_lock,
    write_status,
)
from duotape.systemd_units import (
    ACTIVATING_STATE,
    ACTIVE_STATE,
    DEACTIVATING_STATE,
    SESSION_UNIT,
    ManagerStopState,
    UnitError,
    UnitStarter,
    read_manager_stop_state,
    session_properties,
    start_transient_unit,
    stop_unit,
    unit_active_state,
    unit_invocation_id,
)
from duotape.transcription_phase import TranscriptionPhase, TranscriptionProgress, remove_phase, write_phase
from duotape.transcription_turn import hold_transcription_turn
from duotape.tray_command import launch_tray, start_resident_if_absent, tray_introduced_marker_file
from duotape.watchdog import DeviceDescriptions, HealthWarning, describe_warning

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
LOSSLESS_RECORDING_COMPLETE_MESSAGE = "The lossless recording is complete."
UNEXPECTED_LISTENING_COPY_FAILURE_REASON = "An unexpected error stopped the listening copy"
UNREADABLE_JOB_REASON = "The listening copy's job could not be read"
STARTING_STATE = ACTIVATING_STATE
TRANSITIONAL_STATES = (STARTING_STATE, DEACTIVATING_STATE)
CALL_END_POLL_INTERVAL_S = 15
STOP_POLL_INTERVAL_S = 0.5
STOP_WAIT_LIMIT_S = 180
STOP_WAIT_HELP = (
    "return only once the files are saved; exit 1 if the recording failed, was discarded with something left "
    f"behind, or is still saving after {STOP_WAIT_LIMIT_S} s"
)
STOPPING_STATE = DEACTIVATING_STATE
# What a stopping session is still doing, in "already stopping; saving the recording" and "still saving after 180 s".
SAVING_VERB = "saving"
DISCARDING_VERB = "discarding"
# What `duotape status` calls a discarded last session; its `--json` phase stays "cancelled".
DISCARDED_SESSION_WORD = "discarded"
# Phases a session writes at its end. Its unit runs a moment longer (it starts the listening copy's and the
# transcript's units, says how a discard ended, or closes what a failed start had started), and `duotape status`
# already says how it ended.
ENDED_PHASES = frozenset({SessionPhase.SAVED, SessionPhase.FAILED, SessionPhase.CANCELLED})
CALL_END_WAIT_LIMIT_S = 2 * 3600
USAGE_EXIT_CODE = 2
INTERRUPTED_EXIT_CODE = 130  # the shell's convention for a command ended by Ctrl-C: 128 + SIGINT
# The same convention for a command ended by SIGTERM, which is how systemd stops a unit.
TERMINATED_EXIT_CODE = 128 + signal.SIGTERM
TRANSCRIPTION_INTERRUPTED_MESSAGE = "transcription interrupted; no transcript was written"
STOP_WAIT_INTERRUPTED_MESSAGE = "stopped waiting; the recording is still being saved; see 'duotape status'"
DISCARD_INTERRUPTED_MESSAGE = "interrupted; see 'duotape status'"
INTERRUPTED_MESSAGE = "interrupted"
STOPPED_BEFORE_SUPERVISOR_MESSAGE = "stopped before the supervisor started"
ALREADY_RECORDING_MESSAGE = "already recording; stop it with your duotape key or 'duotape stop'"
RECORDING_STARTED_TIME_FORMAT = "%H:%M"
BUSY_MESSAGE = "still starting or saving; try again in a moment"


@dataclass
class CliDependencies:
    """What the command line touches outside itself (replaced in tests)."""

    paths: RuntimePaths
    load_settings: Callable[[], Settings]
    unit_state: Callable[[str], str]
    start_unit: UnitStarter
    stop_unit: Callable[..., None]
    notify: OneOffNotifier
    wall_clock: Callable[[], float]
    # Looked up only by the commands that start a unit, so status, stop and doctor work without a launcher.
    find_launcher: Callable[[], Path]
    environment: Mapping[str, str]
    # Closes the OBS a crashed session left open; no default, so that no test can reach a real OBS.
    close_leftover_obs: Callable[[], bool]
    # Shows a notification again with buttons and serves it; no default, so that no test can reach a real one.
    serve_buttons: Callable[[ButtonNotice, Sequence[NoticeButton]], bool]
    # Whether the command can ask a question: stdin and stderr are a terminal. No defaults, so no test reads a real one.
    is_interactive: Callable[[], bool]
    # Shows the prompt on stderr and returns the line typed on stdin; end of input returns "".
    ask: Callable[[str], str]
    # The InvocationID of a unit's current run, or None; names the recording ``discard`` asks about.
    unit_invocation_id: Callable[[str], str | None]
    # Asks the running supervisor to discard its recording; raises SessionControlError when it cannot be reached.
    request_discard: Callable[[str], str]
    # Shows a launch notice in place of the last one (the id file is the first argument); no default, as notify.
    notify_replacing: Callable[[Path, str, str], None]
    # The empty file that says the first-launch notice was shown; no default, so no test touches the real one.
    tray_introduced_marker_file: Path
    # Whether a tray shows icons: True, False, or None when it cannot be told (no PyGObject, no session bus); no
    # default, so no test asks a real bus.
    read_tray_host_presence: Callable[[], bool | None]
    # Whether another app captures a microphone now, a call (it raises PipeWireError when PipeWire cannot be read); no
    # default, so no test reads the real audio graph.
    is_call_running: Callable[[Settings], bool]
    # Whether a systemd manager is stopping, asked by a job its stop signal ends (``read_manager_stop_state``): a
    # logout or a power-off keeps its mark, a stop by hand removes it. No default, so no test asks the real managers.
    read_manager_stop_state: Callable[[], ManagerStopState]
    # Waits for the transcription turn, then holds it for a ``with`` block (``transcription_turn.py``). Only the
    # transcription unit takes it, in the runtime folder it is given.
    hold_transcription_turn: Callable[[RuntimePaths], contextlib.AbstractContextManager[None]] = hold_transcription_turn
    sleep: Callable[[float], None] = time.sleep
    # Seconds that only go forward, for the transcription's wait for the call.
    monotonic_clock: Callable[[], float] = time.monotonic


def close_leftover_obs() -> bool:
    """Close the OBS a crashed session left open; the code that does it is loaded only when this runs."""
    from duotape.crash_recovery import close_leftover_obs as close_obs_in_its_unit

    return close_obs_in_its_unit()


def is_terminal_session() -> bool:
    """Return whether both stdin and stderr are a terminal, so a question can be asked and answered."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def ask_on_terminal(prompt: str) -> str:
    """Show ``prompt`` on stderr and return the line typed on stdin; end of input returns an empty string."""
    print(prompt, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline()


def is_call_running(settings: Settings) -> bool:
    """Return whether another app captures a microphone now: a call, which a transcription waits out.

    The code that reads PipeWire is loaded only when this runs.

    Parameters
    ----------
    settings
        The apps whose microphone use is not a call (``[guard] ignored_capture_apps``).

    Raises
    ------
    PipeWireError
        If PipeWire cannot be read.
    """
    from duotape.audio_devices import is_call_in_progress
    from duotape.pipewire_graph import read_graph

    return is_call_in_progress(read_graph(), settings.ignored_capture_apps, ())


def request_discard(invocation_id: str) -> str:
    """Ask the supervisor to discard its recording; the code that does it is loaded only when this runs."""
    from duotape.session_control import request_discard as request_discard_over_dbus

    return request_discard_over_dbus(invocation_id)


def production_cli_dependencies() -> CliDependencies:
    """Return the real dependencies."""
    return CliDependencies(
        paths=runtime_paths(),
        load_settings=load_settings,
        unit_state=unit_active_state,
        start_unit=start_transient_unit,
        stop_unit=stop_unit,
        notify=notify_once,
        wall_clock=time.time,
        find_launcher=launcher_path,
        environment=dict(os.environ),
        close_leftover_obs=close_leftover_obs,
        serve_buttons=serve_buttons,
        is_interactive=is_terminal_session,
        ask=ask_on_terminal,
        unit_invocation_id=unit_invocation_id,
        request_discard=request_discard,
        notify_replacing=notify_replacing,
        tray_introduced_marker_file=tray_introduced_marker_file(),
        read_tray_host_presence=read_tray_host_presence,
        is_call_running=is_call_running,
        read_manager_stop_state=read_manager_stop_state,
    )


TRANSCRIPT_READY_SUMMARY = "Transcript ready"
GNOME_SHORTCUT_ACTIONS = ("install", "check", "uninstall")
TRANSCRIBE_DESCRIPTION = (
    "Transcribe a recording locally, each speaker from their own audio. It reads duotape's .mka (two mono streams: "
    "the other side and you), an OBS recording from duotape's profile (track 2 = you, track 3 = the other side), or "
    "a stereo file: left = the other side, right = you."
)
# Written out because argparse would show the optional recording as [RECORDING]; ``--job`` (hidden) replaces it in
# the units, and the hidden ``--wait-for-call-end`` stays out. ``test_cli.py`` checks it against the parser.
TRANSCRIBE_USAGE = "duotape transcribe [-h] [--language LANGUAGE] [--output OUTPUT] [--notify] RECORDING"
TRANSCRIBE_RECORDING_HELP = "duotape's .mka, an OBS recording, or a stereo file"
TRAY_HELP = "put duotape in the tray (start its icon), or say where it is if it is there already"
DISCARD_HELP = "delete the recording that is running, after asking (the audio and any screen video; nothing is saved)"
TOP_LEVEL_EPILOG = "First run 'duotape doctor'. Documentation: https://github.com/ZviBaratz/duotape#readme"
UNINSTALL_DESKTOP_HELP = (
    "remove the launcher entry, the icons, the OBS control script and the GNOME shortcut "
    "(the config and OBS's profile only when asked; recordings never)"
)


def language_code_argument(value: str) -> str:
    """Return ``value`` if it is a language code; argparse turns the error into a usage message."""
    if not is_language_code(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a language code such as en or de")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="duotape", description="Start-anytime local meeting recorder.", epilog=TOP_LEVEL_EPILOG
    )
    parser.add_argument("--version", action="version", version=f"duotape {__version__}")
    parser.add_argument("--print-default-config", action="store_true", help="print a commented config file and exit")
    subcommands = parser.add_subparsers(dest="command", metavar="COMMAND")
    subcommands.add_parser("toggle", help="start a recording, or stop the one that is running")
    start_parser = subcommands.add_parser("start", help="start a recording")
    _add_recording_options(start_parser)
    # What the launcher's menu entries add: the recording also leaves duotape in the tray (``[launcher] stay_in_tray``).
    start_parser.add_argument("--from-launcher", action="store_true", help=argparse.SUPPRESS)
    stop_parser = subcommands.add_parser("stop", help="stop the recording and save it")
    stop_parser.add_argument("--wait", action="store_true", help=STOP_WAIT_HELP)
    stop_parser.add_argument("--no-transcribe", action="store_true", help="skip the transcript this time")
    discard_parser = subcommands.add_parser("discard", help=DISCARD_HELP)
    discard_parser.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    status_parser = subcommands.add_parser("status", help="show whether a recording is running")
    status_parser.add_argument("--json", action="store_true", help="print the status as JSON (for status bars)")
    transcribe_parser = subcommands.add_parser(
        "transcribe",
        help="transcribe a recording locally",
        description=TRANSCRIBE_DESCRIPTION,
        usage=TRANSCRIBE_USAGE,
    )
    # Optional only for the units, which pass --job instead; for a person it is required (see TRANSCRIBE_USAGE).
    transcribe_parser.add_argument(
        "recording", type=Path, nargs="?", metavar="RECORDING", help=TRANSCRIBE_RECORDING_HELP
    )
    # The session's transcription unit passes a job file instead, so its arguments do not name the meeting.
    transcribe_parser.add_argument("--job", type=Path, help=argparse.SUPPRESS)
    transcribe_parser.add_argument(
        "--language", type=language_code_argument, help="spoken language (default: from the config)"
    )
    transcribe_parser.add_argument("--output", type=Path, help="transcript path (default: next to the recording)")
    transcribe_parser.add_argument("--wait-for-call-end", action="store_true", help=argparse.SUPPRESS)
    transcribe_parser.add_argument("--notify", action="store_true", help="show a notification when done")
    subcommands.add_parser("doctor", help="check that everything duotape needs is in place (changes nothing)")
    subcommands.add_parser("setup-obs", help="create the OBS Meeting profile and install the control script")
    subcommands.add_parser("tray", help=TRAY_HELP)
    _add_desktop_commands(subcommands)
    subcommands.add_parser("_tray")
    session_parser = subcommands.add_parser("_session")
    session_parser.add_argument("--mode", choices=RECORDING_MODES, required=True)
    session_parser.add_argument("--language", type=language_code_argument, required=True)
    session_parser.add_argument("--no-transcribe", action="store_true")
    subcommands.add_parser("_after-session")
    listening_copy_parser = subcommands.add_parser("_listening-copy")
    listening_copy_parser.add_argument("--job", type=Path, required=True)
    subcommands.add_parser("_catch-up")
    return parser


def _add_desktop_commands(subcommands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the commands that set up the desktop: they run without a login session (see ``SETUP_COMMAND_HANDLERS``)."""
    subcommands.add_parser(
        "install-desktop", help="add the launcher entry, the icons and (if there is none) a config for this user"
    )
    uninstall_parser = subcommands.add_parser(
        "uninstall-desktop", help=UNINSTALL_DESKTOP_HELP, description=UNINSTALL_DESKTOP_HELP
    )
    uninstall_parser.add_argument("--purge-config", action="store_true", help="also remove the config")
    uninstall_parser.add_argument(
        "--remove-obs-profile", action="store_true", help="also remove OBS's profile and collection from setup-obs"
    )
    shortcut_parser = subcommands.add_parser("gnome-shortcut", help="add, check or remove the GNOME keyboard shortcut")
    shortcut_parser.add_argument("action", choices=GNOME_SHORTCUT_ACTIONS)
    shortcut_parser.add_argument("--binding", help="the key, e.g. '<Super><Alt>r' (the default)")


def _add_recording_options(parser: argparse.ArgumentParser) -> None:
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--audio-only", dest="mode", action="store_const", const=AUDIO_MODE, help="no screen video")
    mode_group.add_argument("--video", dest="mode", action="store_const", const=VIDEO_MODE, help="screen video too")
    parser.add_argument(
        "--language",
        type=language_code_argument,
        help="spoken language for the transcript, e.g. en or de (default: from the config)",
    )
    parser.add_argument("--title", help="short title used in the folder name")
    parser.add_argument("--no-transcribe", action="store_true", help="skip the transcript this time")


def _requested_mode(arguments: argparse.Namespace, settings: Settings) -> str:
    return getattr(arguments, "mode", None) or settings.default_mode


def _session_command(arguments: argparse.Namespace, settings: Settings, launcher: Path) -> list[str]:
    """Build the session unit's command; the title goes in a private file instead (``session_request.py``)."""
    mode = _requested_mode(arguments, settings)
    language = getattr(arguments, "language", None) or settings.language
    wants_transcript = settings.transcribe_after_stop and not getattr(arguments, "no_transcribe", False)
    command = [str(launcher), "_session", f"--mode={mode}", f"--language={language}"]
    return command if wants_transcript else [*command, "--no-transcribe"]


def _start_session(arguments: argparse.Namespace, dependencies: CliDependencies, settings: Settings) -> None:
    """Start the session unit, first marking the session as starting.

    If the unit dies before its supervisor writes a status of its own (a missing library, a crash while loading),
    the unit's after-session step finds this mark and reports it. Without the mark such a death was silent: the key
    press had already succeeded, and nothing was recording.
    """
    # Looked up first: a missing launcher must not leave a title file or a mark that no unit would replace.
    launcher = dependencies.find_launcher()
    status_file = dependencies.paths.status_file
    started_at = datetime.fromtimestamp(dependencies.wall_clock()).isoformat(timespec="seconds")
    starting_mark = SessionStatus(SessionPhase.STARTING, _requested_mode(arguments, settings), started_at, folder="")
    # Every local user can read a process's arguments; the session's run for the whole meeting. Written before
    # the mark, so a title that cannot be written leaves no mark that no unit would ever replace.
    write_session_title(dependencies.paths, getattr(arguments, "title", None) or settings.default_title)
    write_status(status_file, starting_mark)
    try:
        dependencies.start_unit(
            SESSION_UNIT,
            _session_command(arguments, settings, launcher),
            properties=session_properties(launcher),
            environment=dependencies.environment,
            description="duotape recording",
        )
    except UnitError:
        # No unit, so no after-session step: nothing else would ever replace the mark.
        starting_mark.phase = SessionPhase.FAILED
        write_status(status_file, starting_mark)
        remove_session_title(dependencies.paths)
        raise
    record_toggle(dependencies.paths.toggle_stamp_file, dependencies.wall_clock())


def _notify_busy(dependencies: CliDependencies) -> None:
    dependencies.notify("duotape is still starting or saving", "Try again in a moment.")


def _say_why_nothing_was_done(message: str) -> None:
    """Tell the terminal why ``start`` or ``toggle`` did nothing (the notification is sent separately)."""
    print(f"duotape: {message}", file=sys.stderr)


def command_toggle(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Stop the running recording, or start one."""
    paths = dependencies.paths
    with toggle_lock(paths.toggle_lock_file):
        now_s = dependencies.wall_clock()
        if is_debounced(paths.toggle_stamp_file, now_s):
            return 0
        state = dependencies.unit_state(SESSION_UNIT)
        if state == ACTIVE_STATE:
            dependencies.stop_unit(SESSION_UNIT, wait=False)
            record_toggle(paths.toggle_stamp_file, now_s)
        elif state in TRANSITIONAL_STATES:
            _notify_busy(dependencies)
            # When the key runs it, this line goes to the journal; on a terminal it explains the silence.
            _say_why_nothing_was_done(BUSY_MESSAGE)
            return 1
        else:
            # Only a start needs the settings. A stop must work even while the config file is invalid.
            _start_session(arguments, dependencies, dependencies.load_settings())
    return 0


def command_start(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Start a recording unless one is running."""
    settings = dependencies.load_settings()
    with toggle_lock(dependencies.paths.toggle_lock_file):
        state = dependencies.unit_state(SESSION_UNIT)
        if state == ACTIVE_STATE:
            dependencies.notify("Already recording", "Stop it with your duotape key or 'duotape stop'.")
            _say_why_nothing_was_done(ALREADY_RECORDING_MESSAGE)
            return 1
        if state in TRANSITIONAL_STATES:
            _notify_busy(dependencies)
            _say_why_nothing_was_done(BUSY_MESSAGE)
            return 1
        _start_session(arguments, dependencies, settings)
    # Only after the session unit started, so the resident finds a present state and stays hidden; never after a
    # refused or failed start (those return or raise above).
    if arguments.from_launcher and settings.launcher_stay_in_tray:
        start_resident_if_absent(dependencies)
    return 0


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


def command_stop(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Stop the running recording (a no-op when none is running).

    With ``--wait``, it exits 1 when the recording failed, was discarded with something left, or was still saving when
    the wait ran out, so a script can rely on ``duotape stop --wait && …``. A session already stopping for a discard
    is said to be discarding, not saving.
    """
    state = dependencies.unit_state(SESSION_UNIT)
    if state == STOPPING_STATE:
        status = read_status(dependencies.paths.status_file)
        is_discard_under_way = status is not None and status.is_discard_requested
        still_working_verb = DISCARDING_VERB if is_discard_under_way else SAVING_VERB
        print(f"duotape: already stopping; {still_working_verb} the recording")
        return _wait_and_report_the_save(dependencies, still_working_verb) if arguments.wait else 0
    if state not in (ACTIVE_STATE, STARTING_STATE):
        print("duotape: not recording")
        return 0
    if arguments.no_transcribe:
        request_stop_without_transcription(dependencies.paths)
    # The stop is always queued, then polled: a video session's save can outlast systemctl's call timeout.
    dependencies.stop_unit(SESSION_UNIT, wait=False)
    return _wait_and_report_the_save(dependencies) if arguments.wait else 0


def _wait_and_report_the_save(dependencies: CliDependencies, still_working_verb: str = SAVING_VERB) -> int:
    """Wait until the session that is stopping is saved (or discarded), say how it ended, and return the exit code.

    Parameters
    ----------
    dependencies
        Where the unit's state and the session's status are read.
    still_working_verb
        What the session is still doing if the wait runs out: ``SAVING_VERB``, or ``DISCARDING_VERB`` for a discard.

    Returns
    -------
    int
        1 when the recording failed, was discarded with something left, or was still being stopped when the wait ran
        out (the line goes to stderr), else 0.
    """
    if not wait_until_saved(dependencies, still_working_verb):
        return 1
    status = read_status(dependencies.paths.status_file)
    is_a_failed_end = _is_a_failed_end(status)
    print(describe_saved_session(status), file=sys.stderr if is_a_failed_end else sys.stdout)
    return 1 if is_a_failed_end else 0


def _is_a_failed_end(status: SessionStatus | None) -> bool:
    """Return whether a session that has just stopped ended badly: it failed, or its discard left something behind."""
    if status is None:
        return False
    if status.phase == SessionPhase.FAILED:
        return True
    return _is_a_discard(status) and bool(status.warnings)


def _is_a_discard(status: SessionStatus) -> bool:
    """Return whether a status is the end of a confirmed discard: cancelled, with the discard's mark."""
    return status.phase == SessionPhase.CANCELLED and status.is_discard_requested


def describe_saved_session(status: SessionStatus | None) -> str:
    """Return the terminal line saying how a session that has just stopped ended.

    Parameters
    ----------
    status
        The session's status file, or None when there is none.

    Returns
    -------
    str
        The saved folder, with the problems of a save that had any; a failure, with the meeting folder when it has
        one; a discard, with the items it left; a cancellation; or a plain "stopped" for any other or missing status.
    """
    if status is not None and status.phase == SessionPhase.SAVED:
        saved_line = f"duotape: saved in {status.folder}"
        if not status.warnings:
            return saved_line
        # Each problem is a sentence of its own, as the "Saved …, with problems" notification lists them.
        problems = " ".join(status.warnings)
        return f"{saved_line}; with problems: {problems}"
    if status is not None and status.phase == SessionPhase.FAILED:
        failed_line = f"duotape: the recording failed; see 'journalctl --user -u {SESSION_UNIT}'"
        if not status.folder:
            return failed_line
        # A crash's notification says what was recorded is in this folder; a save with no audio also names it.
        return f"{failed_line}; the meeting folder is {status.folder}"
    if status is not None and _is_a_discard(status):
        if not status.warnings:
            return f"duotape: {DISCARDED_CLEANLY_MESSAGE}"
        # Each item left is a sentence of its own, as the discard's notification lists them.
        items_left = " ".join(status.warnings)
        return f"duotape: {DISCARDED_WITH_PROBLEMS_MESSAGE}: {items_left}"
    if status is not None and status.phase == SessionPhase.CANCELLED:
        return "duotape: cancelled; nothing was saved"
    return "duotape: stopped"


def wait_until_saved(dependencies: CliDependencies, still_working_verb: str = SAVING_VERB) -> bool:
    """Wait until the session unit has finished stopping, for at most ``STOP_WAIT_LIMIT_S``.

    Parameters
    ----------
    dependencies
        Where the unit's state is read.
    still_working_verb
        What the session is still doing when the limit runs out: "saving", or "discarding" for a discard.

    Returns
    -------
    bool
        True when the unit stopped in time, False when the limit ran out (a message says so).
    """
    for _poll in range(int(STOP_WAIT_LIMIT_S / STOP_POLL_INTERVAL_S)):
        if dependencies.unit_state(SESSION_UNIT) not in (ACTIVE_STATE, STARTING_STATE, STOPPING_STATE):
            return True
        dependencies.sleep(STOP_POLL_INTERVAL_S)
    journal_command = f"journalctl --user -u {SESSION_UNIT}"
    print(f"duotape: still {still_working_verb} after {STOP_WAIT_LIMIT_S} s; see '{journal_command}'", file=sys.stderr)
    return False


def _describe_last_session(status: SessionStatus | None) -> str:
    """Return how the last session ended and where its files are, in parentheses, or nothing when none is known.

    A confirmed discard is named "discarded" (its phase is still ``cancelled``); a plain cancel stays "cancelled".
    """
    if status is None:
        return ""
    ending_word = DISCARDED_SESSION_WORD if _is_a_discard(status) else str(status.phase)
    # A cancelled start, or one that failed before it had a meeting folder, has no folder to name.
    session_details = [ending_word, status.folder] if status.folder else [ending_word]
    return f" (last session: {', '.join(session_details)})"


def elapsed_seconds_since(started_at: str, now_s: float) -> int | None:
    """Return the whole seconds from ``started_at`` to ``now_s``, never negative, or None when it cannot be parsed.

    The wall clock is used, so after a suspend the elapsed time includes the suspended time. A naive ``started_at``
    (how the supervisor writes it) is local time.

    Parameters
    ----------
    started_at
        The ISO timestamp from the status file.
    now_s
        The current wall-clock time, in seconds since the epoch.

    Returns
    -------
    int | None
        The elapsed whole seconds, or None when ``started_at`` is not a timestamp.
    """
    try:
        started_s = datetime.fromisoformat(started_at).timestamp()
    except (TypeError, ValueError):
        return None
    return max(0, int(now_s - started_s))


def describe_activity(status: SessionStatus, elapsed_s: int | None) -> str:
    """Return the first line of ``duotape status``: what the session is doing, and for how long when it records.

    Parameters
    ----------
    status
        The session's status file.
    elapsed_s
        The whole seconds since the session started, or None when the start time cannot be read (no time is shown).

    Returns
    -------
    str
        "Recording 12:34 · audio only" while recording; plain "Starting…" while starting, since the supervisor's
        starting mode is "audio only" all through OBS's load; "Saving…" while stopping, or "Discarding…" for a
        confirmed discard, as the tray says; else the phase and the mode.
    """
    if status.phase == SessionPhase.RECORDING:
        return describe_recording(elapsed_s, status.mode)
    if status.phase == SessionPhase.STARTING:
        return "Starting…"
    if status.phase == SessionPhase.STOPPING:
        return DISCARDING_STATUS if status.is_discard_requested else "Saving…"
    return f"{status.phase} · {describe_mode(status.mode)}"


def describe_status_warning(warning: str, status: SessionStatus) -> str:
    """Return a health warning in words (its summary), or the text itself when it is not a known warning.

    Parameters
    ----------
    warning
        The warning's key, as the status file holds it.
    status
        The status file, whose device descriptions the summary is built with.

    Returns
    -------
    str
        The warning's summary, or ``warning`` itself when it is not a known one.
    """
    try:
        known_warning = HealthWarning(warning)
    except ValueError:
        return warning
    devices = DeviceDescriptions(
        microphone=status.microphone_description or status.microphone,
        speaker=status.speaker_description or status.speaker,
    )
    summary, _body = describe_warning(known_warning, devices)
    return summary


def command_status(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Print whether a recording is running, and its details."""
    state = dependencies.unit_state(SESSION_UNIT)
    status = read_status(dependencies.paths.status_file)
    is_active = state == ACTIVE_STATE
    if arguments.json:
        report = {**(asdict(status) if status else {}), "active": is_active, "unit_state": state}
        elapsed_s = elapsed_seconds_since(status.started_at, dependencies.wall_clock()) if status else None
        if is_active and elapsed_s is not None:
            report["elapsed_seconds"] = elapsed_s
        print(json.dumps(report))
        return 0
    has_session_ended = status is not None and status.phase in ENDED_PHASES
    if not is_active or has_session_ended:
        print(f"not recording{_describe_last_session(status)}")
        return 0
    if status is None:
        print(f"session unit {state}; no status yet")
        return 0
    elapsed_s = elapsed_seconds_since(status.started_at, dependencies.wall_clock())
    print(describe_activity(status, elapsed_s))
    # A session that is still starting has not named some of these yet.
    known_details = {
        "microphone": status.microphone_description or status.microphone,
        "speaker": status.speaker_description or status.speaker,
        "folder": status.folder,
    }
    for label, value in known_details.items():
        if value:
            print(f"{label}: {value}")
    for warning in status.warnings:
        print(f"warning: {describe_status_warning(warning, status)}")
    if status.video_note:
        print(f"video: {status.video_note}")
    return 0


def _wait_for_call_end(settings: Settings, wait_limit_s: float, dependencies: CliDependencies) -> float:
    """Hold the transcription while another app captures a microphone, so it never shares the GPU with a call.

    It stops waiting after ``wait_limit_s``, and when PipeWire cannot be read; the transcription then goes on anyway.
    A limit of 0 checks nothing.

    Parameters
    ----------
    settings
        The apps whose microphone use is not a call.
    wait_limit_s
        The longest wait, on ``dependencies.monotonic_clock``.
    dependencies
        The call check, the clock and the sleep between checks.

    Returns
    -------
    float
        The seconds this wait took, so that a later wait can be given what is left of the budget.
    """
    from duotape.pipewire_graph import PipeWireError

    wait_start_s = dependencies.monotonic_clock()
    deadline_s = wait_start_s + wait_limit_s
    while dependencies.monotonic_clock() < deadline_s:
        try:
            is_call = dependencies.is_call_running(settings)
        except PipeWireError as err:
            LOGGER.warning("cannot check for a call: %s", err)
            break
        if not is_call:
            break
        dependencies.sleep(CALL_END_POLL_INTERVAL_S)
    return dependencies.monotonic_clock() - wait_start_s


def _report_transcription_failure(failure: str, arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Print why the transcription failed, notify if asked to, and return the failure exit code."""
    print(f"duotape: {failure}", file=sys.stderr)
    if arguments.notify:
        dependencies.notify("Transcription failed", failure, Urgency.CRITICAL, icon=ICON_WARNING)
    return 1


def _print_progress(message: str) -> None:
    """Print a progress line on stderr, where the transcript's path on stdout stays clean."""
    print(f"duotape: {message}", file=sys.stderr)


def command_transcribe(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Transcribe a recording locally.

    The transcription unit (``--job``) makes one transcript at a time: once the call has ended, it waits for the
    transcription turn and holds it until its transcript is written or its failure reported, then lets it go before
    "Transcript ready" serves its buttons. With the turn taken, it waits for a call that began meanwhile to end too.
    Both waits for the call share one ``CALL_END_WAIT_LIMIT_S`` budget: the second gets what the first left. The wait
    for the turn does not count against it.

    The unit also keeps the transcript's mark in the meeting folder (``due_work.py``). It counts an attempt on it as it
    begins to make the transcript, after both waits, and removes it once the transcript is written or its failure
    reported. A recording that is not a file leaves the mark as it is, and so does a stop signal, unless the job was
    stopped by hand (``_settle_the_mark_after_a_stop``). A terminal transcription has no mark.

    Only the unit's whisper.cpp runs have a time limit (``whisper_time_limit.py``): one still working after four times
    the length of its audio, and at least 30 minutes, is stopped and reported as "Transcription failed", and its mark
    removed like any reported failure's, so it is not tried again. A terminal transcription has no limit.
    """
    from duotape.transcription import TranscriptionError, transcribe_recording
    from duotape.transcription_job import TranscriptionJobError, take_transcription_job

    settings = dependencies.load_settings()
    if arguments.job is not None:
        try:
            job = take_transcription_job(arguments.job)
        except TranscriptionJobError as err:
            return _report_transcription_failure(str(err), arguments, dependencies)
        recording = job.recording
        language = job.language
    else:
        recording = arguments.recording.expanduser().resolve()
        language = arguments.language or settings.language
    if not recording.is_file():
        print(f"duotape: no such recording: {recording}", file=sys.stderr)
        return 1
    is_unit = arguments.job is not None
    own_pid = os.getpid()
    # The unit is stopped with SIGTERM (logout, shutdown, a stop): as SystemExit it unwinds, so the phase file is
    # removed, a running ffmpeg is ended by subprocess.run and a running whisper.cpp by run_with_time_limit (both
    # reaped first), and the work folder is removed by hold_work_folder.
    stop_signal_scope = _stop_signal_exits() if is_unit else contextlib.nullcontext()
    with stop_signal_scope:
        try:
            # The waits for calls share one budget; once it is spent, the transcript is made.
            first_call_wait_s = 0.0
            if arguments.wait_for_call_end:
                if is_unit:
                    _say_transcription_phase(dependencies, own_pid, TranscriptionPhase.WAITING, recording)
                first_call_wait_s = _wait_for_call_end(settings, CALL_END_WAIT_LIMIT_S, dependencies)
            # One transcript at a time: a unit waits here, still saying it waits, while another makes its transcript.
            # A transcription typed in a terminal takes no turn, because waiting there would need words of its own.
            transcription_turn = (
                dependencies.hold_transcription_turn(dependencies.paths) if is_unit else contextlib.nullcontext()
            )
            with transcription_turn:
                if is_unit and arguments.wait_for_call_end:
                    # A call may have begun while another transcription held the turn; this one still says it waits.
                    # Only time spent waiting for calls is charged: the wait for the turn may be longer than 2 hours.
                    call_wait_left_s = max(0.0, CALL_END_WAIT_LIMIT_S - first_call_wait_s)
                    _wait_for_call_end(settings, call_wait_left_s, dependencies)
                if is_unit:
                    # The run begins its work now, so it costs an attempt; a run stopped while it waited cost none.
                    _count_an_attempt(recording, DueKind.TRANSCRIPT)
                    _say_transcription_phase(dependencies, own_pid, TranscriptionPhase.MAKING, recording)
                # The job runs in a unit whose output is the journal, where progress lines would only add noise. Only
                # its whisper.cpp runs have a time limit: one that hung would hold up every later transcript, while a
                # transcription typed in a terminal can be stopped with Ctrl+C.
                try:
                    if is_unit:
                        transcript_path = transcribe_recording(
                            recording, language, settings, arguments.output, limit_whisper_time=True
                        )
                    else:
                        transcript_path = transcribe_recording(
                            recording, language, settings, arguments.output, report_progress=_print_progress
                        )
                except TranscriptionError as err:
                    if is_unit:
                        # A reported failure is final, as after a stop: a retry could say "Transcription failed"
                        # again at every start. A whisper.cpp run stopped at its time limit is one too.
                        _clear_the_due_mark(recording, DueKind.TRANSCRIPT)
                    return _report_transcription_failure(str(err), arguments, dependencies)
                except Exception as err:  # noqa: BLE001  (process boundary: the job runs unattended, in a unit of its own)
                    # Its notification is the only way the job can say it failed; a journal traceback is not enough.
                    LOGGER.exception("the transcription failed unexpectedly")
                    unexpected_failure = f"unexpected error: {type(err).__name__}: {err}"
                    if is_unit:
                        _clear_the_due_mark(recording, DueKind.TRANSCRIPT)
                    return _report_transcription_failure(unexpected_failure, arguments, dependencies)
                if is_unit:
                    _clear_the_due_mark(recording, DueKind.TRANSCRIPT)
        except StopSignalExit:
            # Only a unit turns its stop signal into this exit, wherever it waits or makes the transcript. Still inside
            # the stop signal's scope, so a second stop signal during the managers' check ends the job the same way.
            _settle_the_mark_after_a_stop(recording, DueKind.TRANSCRIPT, dependencies)
            raise
        finally:
            if is_unit:
                _remove_transcription_phase(dependencies, own_pid)
    print(f"Transcript: {transcript_path}")
    if arguments.notify:
        _announce_transcript(transcript_path, arguments, dependencies)
    return 0


def _say_transcription_phase(
    dependencies: CliDependencies, pid: int, phase: TranscriptionPhase, recording: Path
) -> None:
    """Write this unit's phase file, with the recording's start time when its folder's name carries one.

    A phase the tray cannot show is not worth failing the transcription for, so a write error is only logged.
    """
    started_at = folder_started_at(recording.parent)
    recording_started = started_at.strftime(RECORDING_STARTED_TIME_FORMAT) if started_at else ""
    try:
        write_phase(dependencies.paths, pid, TranscriptionProgress(phase, recording_started))
    except OSError as err:
        LOGGER.warning("cannot say the transcription's phase: %s", err)


def _count_an_attempt(recording: Path, kind: DueKind) -> None:
    """Count an attempt on a job's mark as the job begins its work; a mark that cannot be counted is only logged.

    A mark must never cost the job it marks, so no failure here reaches the job.

    Parameters
    ----------
    recording
        The recording the job works on; its meeting folder holds the mark.
    kind
        Which job's mark.
    """
    try:
        count_attempt(recording.parent, kind)
    except OSError as err:
        # The reason only: the error's own text names the meeting folder.
        LOGGER.warning("cannot count an attempt on the %s mark: %s", kind, err.strerror)
    except Exception:  # noqa: BLE001  (fault isolation: a mark must never cost the job it marks)
        LOGGER.exception("cannot count an attempt on the %s mark", kind)


def _clear_the_due_mark(recording: Path, kind: DueKind) -> None:
    """Remove a job's mark once its output is written or its failure reported; a failure to remove it is only logged.

    A mark must never cost the job it marks, so no failure here reaches the job.

    Parameters
    ----------
    recording
        The recording the job worked on; its meeting folder holds the mark.
    kind
        Which job's mark.
    """
    try:
        clear_due_mark(recording.parent, kind)
    except OSError as err:
        # The reason only: the error's own text names the meeting folder.
        LOGGER.warning("cannot remove the %s mark: %s", kind, err.strerror)
    except Exception:  # noqa: BLE001  (fault isolation: a mark must never cost the job it marks)
        LOGGER.exception("cannot remove the %s mark", kind)


def _settle_the_mark_after_a_stop(recording: Path, kind: DueKind, dependencies: CliDependencies) -> None:
    """Keep a stopped job's mark when a systemd manager stops, and remove it when the job was stopped by hand.

    Every stop is SIGTERM. A logout or a power-off stops the job with the rest of the user's units, and the catch-up
    of missed work starts it again at the next start. ``systemctl --user stop`` meant it: its mark is removed, as
    after a reported failure, and nothing is shown, as for any stop. When the managers cannot tell, the mark stays:
    work owed is worth more than a job stopped by hand coming back once. A power-off leaves the job a few seconds; one
    killed before the managers answer keeps its mark too.

    Parameters
    ----------
    recording
        The recording the job worked on; its meeting folder holds the mark.
    kind
        Which job's mark.
    dependencies
        Whether a systemd manager is stopping.
    """
    manager_stop_state = dependencies.read_manager_stop_state()
    if manager_stop_state is ManagerStopState.NOT_STOPPING:
        LOGGER.info("the %s job was stopped by hand: its mark is removed, and it is not started again", kind)
        _clear_the_due_mark(recording, kind)
    elif manager_stop_state is ManagerStopState.STOPPING:
        LOGGER.info("a systemd manager is stopping: the %s job's mark stays, to be started again", kind)
    else:
        LOGGER.info("cannot tell why the %s job was stopped: its mark stays, to be started again", kind)


def _remove_transcription_phase(dependencies: CliDependencies, pid: int) -> None:
    """Remove this unit's phase file; an error is only logged, so it never replaces the transcription's result."""
    try:
        remove_phase(dependencies.paths, pid)
    except OSError as err:
        LOGGER.warning("cannot remove the transcription's phase file: %s", err)


def _announce_transcript(transcript: Path, arguments: argparse.Namespace, dependencies: CliDependencies) -> None:
    """Say the transcript is ready: with buttons in the transcription unit, as a plain notification elsewhere.

    The unit (``--job``) can wait for a click; a terminal command must not, so it only notifies. The plain
    notification is also the fallback when the transcript is gone (moved or deleted since it was written), so no
    button points at a missing file, and when no buttons can be shown.

    Parameters
    ----------
    transcript
        The transcript that was written.
    arguments
        The parsed ``transcribe`` command line.
    dependencies
        Where the notification or the buttons go.
    """
    if arguments.job is not None and transcript.is_file():
        notice = ButtonNotice(TRANSCRIPT_READY_SUMMARY, str(transcript), ICON_APP, Urgency.NORMAL)
        if dependencies.serve_buttons(notice, transcript_buttons(transcript)):
            return
    dependencies.notify(TRANSCRIPT_READY_SUMMARY, str(transcript))


def _notify_no_listening_copy(reason: str, dependencies: CliDependencies) -> int:
    """Tell the user no listening copy is coming, and that the lossless recording is safe; return the exit code."""
    reason_sentence = reason if reason.endswith(".") else f"{reason}."
    notification_body = f"{reason_sentence} {LOSSLESS_RECORDING_COMPLETE_MESSAGE}"
    dependencies.notify(NO_LISTENING_COPY_SUMMARY, notification_body, Urgency.NORMAL, icon=ICON_WARNING)
    return 1


class StopSignalExit(SystemExit):
    """The exit a job's stop signal becomes (``_stop_signal_exits``), told apart from any other exit."""


def _exit_on_stop_signal(_signal_number: int, _frame: object) -> NoReturn:
    """Turn the unit's stop signal into an exit, so the cleanup on the way out runs; Python's default skips it."""
    raise StopSignalExit(TERMINATED_EXIT_CODE)


@contextlib.contextmanager
def _stop_signal_exits() -> Iterator[None]:
    """Make SIGTERM raise ``SystemExit`` inside the block, and put the previous handler back after it.

    systemd stops a unit with SIGTERM, at logout and shutdown among other times. By default the signal ends the
    process at once and leaves a half-written file behind. As ``SystemExit`` it passes ``except Exception`` but runs
    every ``finally`` and ``except BaseException`` cleanup. The handler is kept to the block, so it never fires in
    code that does not expect it.
    """
    previous_handler = signal.signal(signal.SIGTERM, _exit_on_stop_signal)
    try:
        yield
    finally:
        # None means the previous handler was not set from Python; the default is the closest one to put back.
        signal.signal(signal.SIGTERM, signal.SIG_DFL if previous_handler is None else previous_handler)


def _serve_saved_buttons(job: ListeningCopyJob, copy_path: Path | None, dependencies: CliDependencies) -> None:
    """Show "Saved" again with its buttons, unless there is no "Saved", nothing to replace or nowhere to open.

    The copy is written through a directory descriptor, so the meeting folder can be renamed while it is made. A
    folder or a copy that is gone then gets no button: the plain "Saved" stays. A copy the catch-up of missed work
    made has no "Saved" at all; it shows up as "Play" under "Recent recordings".

    Parameters
    ----------
    job
        The job, whose notice is shown again and whose folder "Open folder" opens.
    copy_path
        The listening copy that was written, or None when there is none.
    dependencies
        Where the buttons are served.
    """
    saved_notice = job.saved_notice
    if saved_notice is None:
        return
    if saved_notice.replaces_id == 0:
        # The server never kept the notification (it came through notify-send), so there is none to replace.
        return
    if not job.folder.is_dir():
        return
    playable_copy = copy_path if copy_path is not None and copy_path.exists() else None
    dependencies.serve_buttons(saved_notice, saved_buttons(job.folder, playable_copy))


def command_listening_copy(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Write the listening copy a job file asks for, then show "Saved" again with its buttons.

    This is the listening-copy unit's command. A recording with no two tracks has no copy to write. A stop signal
    during the copy deletes its part file and ends the process with ``TERMINATED_EXIT_CODE``. A job that cannot be
    read, or one the catch-up of missed work started, has no notice to show again, so it serves no buttons; every
    other end serves them, with Play only when a copy exists. A failed copy says "No listening copy" either way.

    The copy's mark in the meeting folder (``due_work.py``) gets an attempt counted as the copy begins, and is removed
    once the copy is written or its failure reported. A stop signal leaves it, unless the copy was stopped by hand
    (``_settle_the_mark_after_a_stop``).
    """
    from duotape.job_files import JobFileError
    from duotape.listening_copy import ListeningCopyError, write_listening_copy
    from duotape.listening_copy_job import take_listening_copy_job

    try:
        job = take_listening_copy_job(arguments.job)
    except JobFileError as err:
        # The error text can name the job file's path; the journal gets it, the notification does not.
        LOGGER.error("%s", err)
        return _notify_no_listening_copy(UNREADABLE_JOB_REASON, dependencies)
    copy_path: Path | None = None
    exit_code = 0
    if job.recording is not None:
        try:
            with _stop_signal_exits():
                try:
                    # Inside the stop signal's scope, so a stop while the mark is written leaves no temporary file.
                    _count_an_attempt(job.recording, DueKind.LISTENING_COPY)
                    copy_path = write_listening_copy(job.recording)
                except StopSignalExit:
                    # Still inside it, so a second stop signal during the managers' check ends the job the same way.
                    _settle_the_mark_after_a_stop(job.recording, DueKind.LISTENING_COPY, dependencies)
                    raise
        except ListeningCopyError as err:
            # Its message is safe to show: it holds no path.
            LOGGER.error("no listening copy: %s", err)
            # A reported failure is final, as after a stop: a retry could say "No listening copy" again at every start.
            _clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
            exit_code = _notify_no_listening_copy(str(err), dependencies)
        except Exception:  # noqa: BLE001  (process boundary: the job runs unattended, in a unit of its own)
            # The notification is the only way the job can say it failed; the traceback may name paths, so only the
            # journal gets it.
            LOGGER.exception("the listening copy failed unexpectedly")
            _clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
            exit_code = _notify_no_listening_copy(UNEXPECTED_LISTENING_COPY_FAILURE_REASON, dependencies)
        else:
            # The unit's output is the journal, which only its owner reads; the live check looks for the path there.
            LOGGER.info("listening copy written: %s", copy_path)
            _clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
    _serve_saved_buttons(job, copy_path, dependencies)
    return exit_code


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
    from duotape.session import SessionSupervisor, production_dependencies
    from duotape.session_dependencies import SessionRequest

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
        parser.error("transcribe needs a recording")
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
            notify("duotape could not do that", str(err), Urgency.CRITICAL, icon=ICON_WARNING)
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
