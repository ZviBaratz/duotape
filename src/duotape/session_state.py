"""The running session's status file, and the small coordination files around ``duotape toggle``."""

from __future__ import annotations

import fcntl
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from pathlib import Path

from duotape.config import AUDIO_MODE, VIDEO_MODE
from duotape.fs_utils import PRIVATE_FILE_MODE, atomic_write_text
from duotape.runtime_paths import RuntimePaths
from duotape.transcript_text import format_timestamp

TOGGLE_DEBOUNCE_S = 2.0


CANCELLED_SUMMARY = "Recording cancelled"
# The summary of the notification that says a session ended before it recorded anything.
START_FAILED_SUMMARY = "Recording did not start"
CANCELLED_BODY = "Stopped as it began; nothing was saved."
# The key of the session's own notification ("Recording", "Saving…", how it ended): each replaces the one before.
RECORDING_NOTIFICATION_KEY = "recording"


# How a recording mode is worded wherever it is shown to the user (the tray menu and the "Recording" notification).
RECORDING_MODE_LABELS = {AUDIO_MODE: "audio only", VIDEO_MODE: "video + audio"}


def describe_mode(mode: str) -> str:
    """Return the words that name a recording mode, or the mode itself when it is not a known one."""
    return RECORDING_MODE_LABELS.get(mode, mode)


def describe_recording(elapsed_s: float | None, mode: str) -> str:
    """Return the line that says a recording is running: the tray menu's status line and ``duotape status``'s first.

    Each caller keeps its own clock: the tray counts monotonic time since the session started, and ``duotape status``
    the wall clock since ``started_at``.

    Parameters
    ----------
    elapsed_s
        The seconds recorded so far, or None when they are not known (the time is then left out).
    mode
        The recording mode, ``"audio"`` or ``"video"``.

    Returns
    -------
    str
        For example ``"Recording 12:34 · audio only"``, or ``"Recording · audio only"`` with no time.
    """
    mode_words = describe_mode(mode)
    if elapsed_s is None:
        return f"Recording · {mode_words}"
    return f"Recording {format_timestamp(elapsed_s)} · {mode_words}"


CLOCK_TIME_FORMAT = "%H:%M"


def clock_time_of(started_at: str) -> str | None:
    """Return the clock time of a status's ``started_at``, as the words and the question show it.

    Parameters
    ----------
    started_at
        An ISO timestamp, as ``SessionStatus.started_at`` holds it.

    Returns
    -------
    str or None
        For example ``"09:36"``; None when the timestamp cannot be read.
    """
    try:
        return datetime.fromisoformat(started_at).strftime(CLOCK_TIME_FORMAT)
    except ValueError:
        return None


class SessionPhase(StrEnum):
    """Where a session is in its life."""

    STARTING = "starting"
    RECORDING = "recording"
    STOPPING = "stopping"
    SAVED = "saved"
    FAILED = "failed"
    CANCELLED = "cancelled"


@dataclass
class SessionStatus:
    """What a status bar, ``duotape status`` and the after-session step need to know about a session.

    Attributes
    ----------
    phase
        The session's phase.
    mode
        ``"video"`` or ``"audio"`` (what is actually being recorded, after any fallback).
    started_at
        ISO timestamp of the start.
    folder
        The meeting's folder.
    microphone, speaker
        The recorded node names.
    microphone_description, speaker_description
        How the recorded devices are named for a person (their PipeWire descriptions, or the node names when a device
        has none). Empty in a status file written before they were recorded.
    warnings
        Health warnings currently active.
    video_note
        Why video is not being recorded, when it was requested but fell back to audio.
    updated_at
        ISO timestamp of the last write.
    is_discard_requested
        Whether the recording is being discarded (confirmed by a person), so the stop that follows deletes it.
        False in a status file written before discarding existed.
    is_obs_asked_to_record
        Whether OBS was asked to record this recording: written before it is asked, and back to False when the control
        script refused the start without asking OBS. Once a start gives OBS up the mode says audio, yet OBS may have
        begun late, so after a crash this is what tells the after-session step to look at OBS. False in a status file
        written before it existed.
    late_video_file
        The clip of an OBS the start asked to record and then gave up on, as its report named it just after the start
        closed that OBS: the seconds it recorded late. Kept so that after a crash the after-session step can rename
        it into the meeting folder (``CrashedVideo.collect``); a clean end collects it itself. It names where OBS
        wrote the clip, which may have been moved since (by a save, or by the after-session step), and is not cleared
        then. Empty when none was named. Empty in a status file written before it existed.
    """

    phase: SessionPhase
    mode: str
    started_at: str
    folder: str
    microphone: str = ""
    speaker: str = ""
    microphone_description: str = ""
    speaker_description: str = ""
    warnings: list[str] = field(default_factory=list)
    video_note: str = ""
    updated_at: str = ""
    is_discard_requested: bool = False
    is_obs_asked_to_record: bool = False
    late_video_file: str = ""


def write_status(path: Path, status: SessionStatus) -> None:
    """Write the status atomically (owner-only), stamping ``updated_at``."""
    status.updated_at = datetime.now().isoformat(timespec="seconds")
    atomic_write_text(path, json.dumps(asdict(status), indent=2))


def read_status(path: Path) -> SessionStatus | None:
    """Read the status file.

    Returns
    -------
    SessionStatus | None
        None when the file is missing or unreadable.
    """
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        saved["phase"] = SessionPhase(saved["phase"])
        return SessionStatus(**saved)
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, KeyError, TypeError, ValueError):
        return None


@contextmanager
def toggle_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive lock while one ``duotape toggle`` decides and acts, so two presses never race."""
    with path.open("a") as lock_file:
        path.chmod(PRIVATE_FILE_MODE)
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def record_toggle(stamp_path: Path, now_s: float) -> None:
    """Remember when a toggle acted (wall-clock seconds)."""
    atomic_write_text(stamp_path, str(now_s))


def is_debounced(stamp_path: Path, now_s: float, window_s: float = TOGGLE_DEBOUNCE_S) -> bool:
    """Return whether a toggle acted less than ``window_s`` ago, so this press is a bounce to ignore."""
    try:
        last_toggle_s = float(stamp_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return False
    return 0 <= now_s - last_toggle_s < window_s


def request_stop_without_transcription(paths: RuntimePaths) -> None:
    """Ask the session that is about to stop not to transcribe this recording."""
    atomic_write_text(paths.stop_request_file, json.dumps({"transcribe": False}))


def consume_stop_request(paths: RuntimePaths) -> bool:
    """Read and clear the stop request; return whether to transcribe (True when nothing was requested)."""
    try:
        request = json.loads(paths.stop_request_file.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return True
    except (OSError, json.JSONDecodeError):
        request = {}
    paths.stop_request_file.unlink(missing_ok=True)
    return bool(request.get("transcribe", True))
