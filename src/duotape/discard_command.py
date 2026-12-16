"""``duotape discard``: ask first, then have the supervisor delete the recording that was asked about.

Nothing is discarded without a typed ``y`` or ``yes`` or ``--yes``. The recording is named by its unit's invocation ID,
read before the question: a recording that ended while the person thought, and a new one that began, is another unit
run with another ID, so the supervisor refuses and nothing is discarded.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from duotape.cli_dependencies import CliDependencies
from duotape.discard import (
    DISCARDED_CLEANLY_MESSAGE,
    DISCARDED_WITH_PROBLEMS_MESSAGE,
    DISCARDING_ANSWER,
    NOT_THAT_RECORDING_ANSWER,
    TOO_LATE_ANSWER,
)
from duotape.session_control import SessionControlError
from duotape.session_state import SessionPhase, SessionStatus, clock_time_of, read_status
from duotape.session_wait import (
    BUSY_MESSAGE,
    DISCARD_INTERRUPTED_MESSAGE,
    DISCARDING_VERB,
    INTERRUPTED_EXIT_CODE,
    STARTING_STATE,
    STOPPING_STATE,
    USAGE_EXIT_CODE,
    describe_saved_session,
    elapsed_seconds_since,
    wait_until_saved,
)
from duotape.systemd_units import ACTIVE_STATE, SESSION_UNIT
from duotape.transcript_text import format_timestamp

YES_ANSWERS = frozenset({"y", "yes"})
NOT_RECORDING_MESSAGE = "not recording"
NOT_DISCARDED_MESSAGE = "not discarded"
NEEDS_A_TERMINAL_MESSAGE = "discard asks first; run it in a terminal, or pass --yes"
RECORDING_ENDED_MESSAGE = f"{NOT_DISCARDED_MESSAGE}: the recording you were asked about has ended"
DISCARD_WAIT_INTERRUPTED_MESSAGE = "stopped waiting; the recording is still being discarded; see 'duotape status'"
DISCARD_NO_ANSWER_MESSAGE = "no answer from the recording; see 'duotape status'"
CONFIRMATION_TAIL = "This cannot be undone. [y/N] "


def run_discard(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Discard the running recording after a confirmation, and say how it ended.

    A Ctrl-C before the request is sent discards nothing and says so; one during the call says only that it was
    interrupted, since the request may have been delivered; one during the wait only stops the waiting.

    Parameters
    ----------
    arguments
        The parsed command line; ``yes`` skips the question.
    dependencies
        The unit, the session's status, the terminal and the supervisor's control.

    Returns
    -------
    int
        0 when the recording was discarded with nothing left; ``USAGE_EXIT_CODE`` when it needed to ask and could not;
        ``INTERRUPTED_EXIT_CODE`` after a Ctrl-C; else 1.
    """
    try:
        decision = _decide_what_to_discard(arguments, dependencies)
    except KeyboardInterrupt:
        print(file=sys.stderr)  # a question's line may have been left unfinished
        return _fail(NOT_DISCARDED_MESSAGE, exit_code=INTERRUPTED_EXIT_CODE)
    if isinstance(decision, int):
        return decision
    invocation_id, status = decision
    return _discard_and_report(invocation_id, status, dependencies)


def _decide_what_to_discard(
    arguments: argparse.Namespace, dependencies: CliDependencies
) -> int | tuple[str, SessionStatus]:
    """Check the recording, and ask; return the exit code when nothing is to be sent, else the confirmed recording.

    A discard that is already under way is waited for and reported, not asked about again.

    Returns
    -------
    int or tuple of (str, SessionStatus)
        An exit code, or the invocation ID of the recording the person confirmed with the status read for it.
    """
    state = dependencies.unit_state(SESSION_UNIT)
    if state == STOPPING_STATE:
        stopping_status = read_status(dependencies.paths.status_file)
        if stopping_status is not None and stopping_status.is_discard_requested:
            return _wait_and_report_the_discard(dependencies)
        return _say_too_late(stopping_status)
    if state not in (ACTIVE_STATE, STARTING_STATE):
        return _fail(NOT_RECORDING_MESSAGE)
    # Read before the question: it is the recording the person is asked about, whatever happens while they think. And
    # read before the status, so that a recording that ends and another that begins between the two reads can only
    # make the question name the newer one, which the supervisor then refuses: never the older one's name with the
    # newer one's ID.
    invocation_id = dependencies.unit_invocation_id(SESSION_UNIT)
    status = read_status(dependencies.paths.status_file)
    if status is None or not status.folder:
        return _fail(BUSY_MESSAGE)  # the session has not named its meeting folder yet
    if invocation_id is None:
        return _fail(NOT_RECORDING_MESSAGE)
    if not arguments.yes:
        exit_code = _ask_for_confirmation(status, dependencies)
        if exit_code is not None:
            return exit_code
    return invocation_id, status


def _ask_for_confirmation(status: SessionStatus, dependencies: CliDependencies) -> int | None:
    """Ask the question; return None on a yes, else the exit code of the command, which discards nothing."""
    if not dependencies.is_interactive():
        return _fail(NEEDS_A_TERMINAL_MESSAGE, exit_code=USAGE_EXIT_CODE)
    question = _build_question(status, dependencies.wall_clock())
    typed_answer = dependencies.ask(question)
    if typed_answer.strip().lower() in YES_ANSWERS:
        return None
    return _fail(NOT_DISCARDED_MESSAGE)


def _build_question(status: SessionStatus, now_s: float) -> str:
    """Return the question: the recording's folder, when it began and how long it has run."""
    folder_name = Path(status.folder).name
    clock_time = clock_time_of(status.started_at)
    elapsed_s = elapsed_seconds_since(status.started_at, now_s)
    time_parts = []
    if clock_time is not None:
        time_parts.append(f"since {clock_time}")
    if elapsed_s is not None:
        time_parts.append(f"{format_timestamp(elapsed_s)} so far")
    details = f" ({', '.join(time_parts)})" if time_parts else ""
    return f"Discard the recording in {folder_name}{details}? {CONFIRMATION_TAIL}"


def _discard_and_report(invocation_id: str, status: SessionStatus, dependencies: CliDependencies) -> int:
    """Send the confirmed discard to the supervisor, wait for it to finish and report how it ended."""
    try:
        answer = dependencies.request_discard(invocation_id)
    except KeyboardInterrupt:
        # The call may have been delivered, so claim neither that it was discarded nor that it was not.
        return _fail(DISCARD_INTERRUPTED_MESSAGE, exit_code=INTERRUPTED_EXIT_CODE)
    except SessionControlError as err:
        # A call that timed out was delivered and may still be carried out; only a missing supervisor is "try again".
        return _fail(BUSY_MESSAGE if err.is_supervisor_missing else DISCARD_NO_ANSWER_MESSAGE)
    if answer == NOT_THAT_RECORDING_ANSWER:
        return _fail(RECORDING_ENDED_MESSAGE)
    if answer == TOO_LATE_ANSWER:
        return _say_too_late(status)
    if answer != DISCARDING_ANSWER:
        unexpected_answer_message = f"{NOT_DISCARDED_MESSAGE}: the supervisor answered {answer!r}"
        return _fail(unexpected_answer_message)
    return _wait_and_report_the_discard(dependencies)


def _wait_and_report_the_discard(dependencies: CliDependencies) -> int:
    """Wait until the session unit has stopped, and say what the discard left behind (Ctrl-C ends the wait only)."""
    try:
        has_stopped = wait_until_saved(dependencies, still_working_verb=DISCARDING_VERB)
    except KeyboardInterrupt:
        print(f"duotape: {DISCARD_WAIT_INTERRUPTED_MESSAGE}", file=sys.stderr)
        return INTERRUPTED_EXIT_CODE
    if not has_stopped:
        return 1
    status = read_status(dependencies.paths.status_file)
    if status is None or status.phase != SessionPhase.CANCELLED:
        # Anything but a cancelled session means the recording was not discarded, or not by this command.
        how_it_ended = describe_saved_session(status).removeprefix("duotape: ")
        return _fail(f"{NOT_DISCARDED_MESSAGE}: {how_it_ended}")
    if status.warnings:
        # Each item left is a sentence of its own, as the discard's notification lists them.
        items_left = " ".join(status.warnings)
        return _fail(f"{DISCARDED_WITH_PROBLEMS_MESSAGE}: {items_left}")
    print(f"duotape: {DISCARDED_CLEANLY_MESSAGE}")
    return 0


def _say_too_late(status: SessionStatus | None) -> int:
    """Say that the recording is already being saved, naming its folder when the status has one."""
    destination = f" to {status.folder}" if status is not None and status.folder else ""
    return _fail(f"too late: it is being saved{destination}")


def _fail(message: str, *, exit_code: int = 1) -> int:
    """Print ``message`` on stderr as duotape's own line, and return ``exit_code``."""
    print(f"duotape: {message}", file=sys.stderr)
    return exit_code
