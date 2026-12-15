"""The ``duotape`` command line: the toggle, start/stop, status, transcription, setup, and the internal unit entries."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import signal
import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import NoReturn

from duotape import __version__
from duotape.button_notice import saved_buttons
from duotape.cli_dependencies import CliDependencies, production_cli_dependencies
from duotape.config import (
    AUDIO_MODE,
    DEFAULT_CONFIG_TEMPLATE,
    RECORDING_MODES,
    VIDEO_MODE,
    ConfigError,
    Settings,
    is_language_code,
)
from duotape.due_work import DueKind
from duotape.fs_utils import PRIVATE_UMASK
from duotape.job_marks import (
    StopSignalExit,
    clear_the_due_mark,
    count_an_attempt,
    settle_the_mark_after_a_stop,
    stop_signal_exits,
)
from duotape.launcher_location import LauncherNotFoundError, launcher_path
from duotape.listening_copy_job import NO_LISTENING_COPY_SUMMARY, ListeningCopyJob
from duotape.notifications import OneOffNotifier, Urgency, notify_once
from duotape.package_data import ICON_WARNING
from duotape.runtime_paths import RuntimeDirError
from duotape.session_request import (
    SessionRequestError,
    remove_session_title,
    take_session_title,
    write_session_title,
)
from duotape.session_state import (
    SessionPhase,
    SessionStatus,
    is_debounced,
    read_status,
    record_toggle,
    request_stop_without_transcription,
    toggle_lock,
    write_status,
)
from duotape.session_wait import (
    BUSY_MESSAGE,
    DISCARD_INTERRUPTED_MESSAGE,
    DISCARDING_VERB,
    INTERRUPTED_EXIT_CODE,
    SAVING_VERB,
    STARTING_STATE,
    STOP_WAIT_LIMIT_S,
    STOPPING_STATE,
    TRANSITIONAL_STATES,
    USAGE_EXIT_CODE,
    _is_a_failed_end,
    describe_saved_session,
    wait_until_saved,
)
from duotape.status_command import command_status
from duotape.systemd_units import (
    ACTIVE_STATE,
    SESSION_UNIT,
    UnitError,
    session_properties,
)
from duotape.transcribe_command import command_transcribe
from duotape.tray_command import launch_tray, start_resident_if_absent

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
STOP_WAIT_HELP = (
    "return only once the files are saved; exit 1 if the recording failed, was discarded with something left "
    f"behind, or is still saving after {STOP_WAIT_LIMIT_S} s"
)
TRANSCRIPTION_INTERRUPTED_MESSAGE = "transcription interrupted; no transcript was written"
STOP_WAIT_INTERRUPTED_MESSAGE = "stopped waiting; the recording is still being saved; see 'duotape status'"
INTERRUPTED_MESSAGE = "interrupted"
STOPPED_BEFORE_SUPERVISOR_MESSAGE = "stopped before the supervisor started"
ALREADY_RECORDING_MESSAGE = "already recording; stop it with your duotape key or 'duotape stop'"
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


def _notify_no_listening_copy(reason: str, dependencies: CliDependencies) -> int:
    """Tell the user no listening copy is coming, and that the lossless recording is safe; return the exit code."""
    reason_sentence = reason if reason.endswith(".") else f"{reason}."
    notification_body = f"{reason_sentence} {LOSSLESS_RECORDING_COMPLETE_MESSAGE}"
    dependencies.notify(NO_LISTENING_COPY_SUMMARY, notification_body, Urgency.NORMAL, icon=ICON_WARNING)
    return 1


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
    (``settle_the_mark_after_a_stop``).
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
            with stop_signal_exits():
                try:
                    # Inside the stop signal's scope, so a stop while the mark is written leaves no temporary file.
                    count_an_attempt(job.recording, DueKind.LISTENING_COPY)
                    copy_path = write_listening_copy(job.recording)
                except StopSignalExit:
                    # Still inside it, so a second stop signal during the managers' check ends the job the same way.
                    settle_the_mark_after_a_stop(job.recording, DueKind.LISTENING_COPY, dependencies)
                    raise
        except ListeningCopyError as err:
            # Its message is safe to show: it holds no path.
            LOGGER.error("no listening copy: %s", err)
            # A reported failure is final, as after a stop: a retry could say "No listening copy" again at every start.
            clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
            exit_code = _notify_no_listening_copy(str(err), dependencies)
        except Exception:  # noqa: BLE001  (process boundary: the job runs unattended, in a unit of its own)
            # The notification is the only way the job can say it failed; the traceback may name paths, so only the
            # journal gets it.
            LOGGER.exception("the listening copy failed unexpectedly")
            clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
            exit_code = _notify_no_listening_copy(UNEXPECTED_LISTENING_COPY_FAILURE_REASON, dependencies)
        else:
            # The unit's output is the journal, which only its owner reads; the live check looks for the path there.
            LOGGER.info("listening copy written: %s", copy_path)
            clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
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
