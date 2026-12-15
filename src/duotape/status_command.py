"""``duotape status``: whether a recording is running, what it is doing and with what, or how the last one ended."""

from __future__ import annotations

import argparse
import json
from dataclasses import asdict

from duotape.cli_dependencies import CliDependencies
from duotape.discard import DISCARDING_STATUS
from duotape.session_state import SessionPhase, SessionStatus, describe_mode, describe_recording, read_status
from duotape.session_wait import _is_a_discard, elapsed_seconds_since
from duotape.systemd_units import ACTIVE_STATE, SESSION_UNIT
from duotape.watchdog import DeviceDescriptions, HealthWarning, describe_warning

# What `duotape status` calls a discarded last session; its `--json` phase stays "cancelled".
DISCARDED_SESSION_WORD = "discarded"
# Phases a session writes at its end. Its unit runs a moment longer (it starts the listening copy's and the
# transcript's units, says how a discard ended, or closes what a failed start had started), and `duotape status`
# already says how it ended.
ENDED_PHASES = frozenset({SessionPhase.SAVED, SessionPhase.FAILED, SessionPhase.CANCELLED})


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
