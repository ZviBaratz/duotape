"""Waiting for a stopping session, how it ended, and the states, words and exit codes ``stop`` and ``discard`` share."""

from __future__ import annotations

import sys
from datetime import datetime

from duotape.cli_dependencies import CliDependencies
from duotape.discard import DISCARDED_CLEANLY_MESSAGE, DISCARDED_WITH_PROBLEMS_MESSAGE
from duotape.session_state import SessionPhase, SessionStatus
from duotape.systemd_units import ACTIVATING_STATE, ACTIVE_STATE, DEACTIVATING_STATE, SESSION_UNIT

STARTING_STATE = ACTIVATING_STATE
TRANSITIONAL_STATES = (STARTING_STATE, DEACTIVATING_STATE)
STOP_POLL_INTERVAL_S = 0.5
STOP_WAIT_LIMIT_S = 180
STOPPING_STATE = DEACTIVATING_STATE
# What a stopping session is still doing, in "already stopping; saving the recording" and "still saving after 180 s".
SAVING_VERB = "saving"
DISCARDING_VERB = "discarding"
USAGE_EXIT_CODE = 2
INTERRUPTED_EXIT_CODE = 130  # the shell's convention for a command ended by Ctrl-C: 128 + SIGINT
DISCARD_INTERRUPTED_MESSAGE = "interrupted; see 'duotape status'"
BUSY_MESSAGE = "still starting or saving; try again in a moment"
# How `duotape stop --wait` ends when the session ended without saving, or saved. `duotape discard` quotes the same
# words, without "duotape: ", when the recording was not discarded.
CANCELLED_MESSAGE = "duotape: cancelled; nothing was saved"
STOPPED_MESSAGE = "duotape: stopped"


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
        return CANCELLED_MESSAGE
    return STOPPED_MESSAGE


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
