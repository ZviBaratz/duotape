"""``duotape toggle``, ``start`` and ``stop``: a recording started, refused or stopped, and a stop waited for."""

from __future__ import annotations

import argparse
import sys
from datetime import datetime
from pathlib import Path

from duotape.cli_dependencies import CliDependencies
from duotape.config import Settings
from duotape.session_request import remove_session_title, write_session_title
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
    DISCARDING_VERB,
    SAVING_VERB,
    STARTING_STATE,
    STOPPING_STATE,
    TRANSITIONAL_STATES,
    _is_a_failed_end,
    describe_saved_session,
    wait_until_saved,
)
from duotape.systemd_units import ACTIVE_STATE, SESSION_UNIT, UnitError, session_properties
from duotape.tray_command import start_resident_if_absent

ALREADY_RECORDING_MESSAGE = "already recording; stop it with your duotape key or 'duotape stop'"
# The notification `duotape start` shows when a recording runs already.
ALREADY_RECORDING_SUMMARY = "Already recording"
ALREADY_RECORDING_BODY = "Stop it with your duotape key or 'duotape stop'."
# The notification shown while the session unit is starting or saving, so the command does nothing.
BUSY_SUMMARY = "duotape is still starting or saving"
BUSY_BODY = "Try again in a moment."
# What `duotape stop` prints when nothing is being recorded.
STOP_NOT_RECORDING_MESSAGE = "duotape: not recording"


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
    dependencies.notify(BUSY_SUMMARY, BUSY_BODY)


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
            dependencies.notify(ALREADY_RECORDING_SUMMARY, ALREADY_RECORDING_BODY)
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
        print(STOP_NOT_RECORDING_MESSAGE)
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
