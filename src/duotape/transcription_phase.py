"""What each transcription unit is doing, for the tray to say: waiting for the call to end, or making the transcript.

A unit (``duotape transcribe --job``) writes one small runtime file named after its process, and removes it when it
ends. A unit killed without unwinding leaves its file behind, so a reader ignores the files of processes that are gone.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from duotape.fs_utils import atomic_write_text
from duotape.runtime_paths import RuntimePaths

LOGGER = logging.getLogger(__name__)

PHASE_FILE_PREFIX = "transcription-phase-"
PHASE_FILE_SUFFIX = ".json"
PHASE_KEY = "phase"
RECORDING_STARTED_KEY = "recording_started"


class TranscriptionPhase(StrEnum):
    """What a transcription unit is doing."""

    WAITING = "waiting"
    MAKING = "making"


@dataclass(frozen=True)
class TranscriptionProgress:
    """One transcription's phase.

    Attributes
    ----------
    phase
        Whether it waits for the call to end or makes the transcript.
    recording_started
        The recording's start as ``09:36``, or an empty string when the meeting folder's name gave none.
    """

    phase: TranscriptionPhase
    recording_started: str


def is_process_alive(pid: int) -> bool:
    """Return whether a process with this id exists, whoever owns it (``os.kill`` with signal 0 sends nothing)."""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def write_phase(paths: RuntimePaths, pid: int, progress: TranscriptionProgress) -> None:
    """Write (or replace) the phase file of the transcription running as ``pid``, atomically and owner-only."""
    content = {PHASE_KEY: str(progress.phase), RECORDING_STARTED_KEY: progress.recording_started}
    atomic_write_text(paths.transcription_phase_file(pid), json.dumps(content))


def remove_phase(paths: RuntimePaths, pid: int) -> None:
    """Remove the phase file of the transcription running as ``pid``; a missing file is fine."""
    paths.transcription_phase_file(pid).unlink(missing_ok=True)


def read_live_phases(paths: RuntimePaths, is_process_alive: Callable[[int], bool]) -> list[TranscriptionProgress]:
    """Return the phase of every transcription whose process is still alive, ordered by process id.

    A file with a malformed name, unreadable or invalid content or an unknown phase, and the file of a dead process,
    is skipped with a debug line; nothing here raises for a bad file.

    Parameters
    ----------
    paths
        The runtime paths holding the phase files.
    is_process_alive
        Whether a process id belongs to a running process.
    """
    pattern = f"{PHASE_FILE_PREFIX}*{PHASE_FILE_SUFFIX}"
    live_phases: list[tuple[int, TranscriptionProgress]] = []
    for phase_file in paths.root.glob(pattern):
        pid_text = phase_file.name.removeprefix(PHASE_FILE_PREFIX).removesuffix(PHASE_FILE_SUFFIX)
        if not pid_text.isascii() or not pid_text.isdigit():
            LOGGER.debug("skipping %s: its name has no process id", phase_file.name)
            continue
        pid = int(pid_text)
        if not is_process_alive(pid):
            LOGGER.debug("skipping %s: process %d is gone", phase_file.name, pid)
            continue
        progress = _read_progress(phase_file)
        if progress is not None:
            live_phases.append((pid, progress))
    return [progress for _pid, progress in sorted(live_phases, key=lambda entry: entry[0])]


def _read_progress(phase_file: os.PathLike[str]) -> TranscriptionProgress | None:
    """Return the progress a phase file holds, or None (with a debug line) when it cannot be read or is invalid."""
    try:
        with open(phase_file, encoding="utf-8") as opened:
            content = json.load(opened)
        phase = TranscriptionPhase(content[PHASE_KEY])
        recording_started = content[RECORDING_STARTED_KEY]
    except (OSError, ValueError, KeyError, TypeError) as err:
        LOGGER.debug("skipping %s: %s", phase_file, err)
        return None
    if not isinstance(recording_started, str):
        LOGGER.debug("skipping %s: recording_started is not text", phase_file)
        return None
    return TranscriptionProgress(phase, recording_started)
