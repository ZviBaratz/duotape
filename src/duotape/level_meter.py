"""Reading the audio recorder's once-a-second level meter: how long a track has been silent, or has stalled."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path

RMS_LEVEL_PATTERN = re.compile(r"lavfi\.astats\.Overall\.RMS_level=(\S+)")
# At or below this RMS level a track carries digital zeros: a dead microphone or a dropped Bluetooth link. A live
# microphone never gets this low; a quiet headset in call mode measured -74 to -95 dBFS (2026-11-24).
DIGITAL_SILENCE_DBFS = -110.0
LEVELS_TAIL_BYTES = 4096


def parse_rms_levels(text: str) -> list[float]:
    """Return every RMS level (dBFS) in ffmpeg ``ametadata`` print output, oldest first; ``-inf`` is pure silence."""
    levels: list[float] = []
    for match in RMS_LEVEL_PATTERN.finditer(text):
        try:
            levels.append(float(match.group(1)))
        except ValueError:
            continue
    return levels


def latest_level_dbfs(path: Path) -> float | None:
    """Return the most recent level in a levels file, reading only its tail.

    Returns
    -------
    float | None
        None when the file does not exist yet or holds no level.
    """
    try:
        with path.open("rb") as levels_file:
            levels_file.seek(0, os.SEEK_END)
            file_size = levels_file.tell()
            levels_file.seek(max(0, file_size - LEVELS_TAIL_BYTES))
            tail_text = levels_file.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return None
    levels = parse_rms_levels(tail_text)
    return levels[-1] if levels else None


def levels_file_size(path: Path) -> int | None:
    """Return a levels file's size in bytes, or None when it does not exist (yet) or cannot be examined."""
    try:
        return path.stat().st_size
    except OSError:
        return None


class StallTracker:
    """Tracks how long a levels file has gone without growing.

    The recorder appends one level per second of audio it receives, silence included. A file that stops growing
    means no audio is arriving on that track at all, which the last level in the file cannot show.
    """

    def __init__(self) -> None:
        self._last_size_bytes: int | None = None
        self._last_growth_s = 0.0
        self._grew_at_last_update = False

    @property
    def grew_at_last_update(self) -> bool:
        """Whether the file had grown at the last update (False while it does not exist)."""
        return self._grew_at_last_update

    def update(self, now_s: float, size_bytes: int | None) -> float:
        """Record the file's size and return how many seconds it has not grown.

        Parameters
        ----------
        now_s
            Seconds since the session started.
        size_bytes
            The levels file's size, or None while it does not exist.

        Returns
        -------
        float
            0 while the file grows, and before it exists: a meter that never wrote anything is the silence
            tracker's case, not a stall.
        """
        self._grew_at_last_update = size_bytes is not None and size_bytes != self._last_size_bytes
        if size_bytes is None:
            return 0.0
        if self._grew_at_last_update:
            self._last_size_bytes = size_bytes
            self._last_growth_s = now_s
            return 0.0
        return now_s - self._last_growth_s


@dataclass(frozen=True)
class TrackStalls:
    """How long each track's meter has not grown, and how often the other's grew meanwhile.

    Attributes
    ----------
    mic_stalled_for_s, far_side_stalled_for_s
        How long each track's levels file has not grown (``StallTracker.update``).
    far_side_growths_since_mic_grew, mic_growths_since_far_side_grew
        At how many checks the other track's file grew since this one's last grew. While a track stays frozen this
        only rises: a pause of the other track does not lower it.
    """

    mic_stalled_for_s: float
    far_side_stalled_for_s: float
    far_side_growths_since_mic_grew: int
    mic_growths_since_far_side_grew: int


class TwoTrackStallTracker:
    """Tracks the stalls of a recording's two tracks, and whether the other track went on during each.

    ffmpeg reads both inputs in step, so a device that stops delivering audio freezes both meters; a track whose
    meter froze while the other's kept growing is one that stopped on its own (a stream that ended, say).
    """

    def __init__(self) -> None:
        self._mic = StallTracker()
        self._far_side = StallTracker()
        self._far_side_growths_since_mic_grew = 0
        self._mic_growths_since_far_side_grew = 0

    def update(self, now_s: float, *, mic_size_bytes: int | None, far_side_size_bytes: int | None) -> TrackStalls:
        """Record both levels files' sizes at one check, and return the tracks' stalls.

        Parameters
        ----------
        now_s
            Seconds since the session started.
        mic_size_bytes, far_side_size_bytes
            Each levels file's size, or None while it does not exist.
        """
        mic_stalled_for_s = self._mic.update(now_s, mic_size_bytes)
        far_side_stalled_for_s = self._far_side.update(now_s, far_side_size_bytes)
        self._far_side_growths_since_mic_grew = _growths_since(
            self._far_side_growths_since_mic_grew, self._mic.grew_at_last_update, self._far_side.grew_at_last_update
        )
        self._mic_growths_since_far_side_grew = _growths_since(
            self._mic_growths_since_far_side_grew, self._far_side.grew_at_last_update, self._mic.grew_at_last_update
        )
        return TrackStalls(
            mic_stalled_for_s=mic_stalled_for_s,
            far_side_stalled_for_s=far_side_stalled_for_s,
            far_side_growths_since_mic_grew=self._far_side_growths_since_mic_grew,
            mic_growths_since_far_side_grew=self._mic_growths_since_far_side_grew,
        )


def _growths_since(other_growths: int, has_this_grown: bool, has_the_other_grown: bool) -> int:
    """Return the other track's growth count since this one last grew, after one more check."""
    if has_this_grown:
        return 0
    return other_growths + 1 if has_the_other_grown else other_growths


class SilenceTracker:
    """Tracks how long a track has stayed at digital silence.

    Parameters
    ----------
    threshold_dbfs
        Levels at or below this count as silence; a missing level counts as silence too.
    """

    def __init__(self, threshold_dbfs: float = DIGITAL_SILENCE_DBFS) -> None:
        self._threshold_dbfs = threshold_dbfs
        self._silent_since_s: float | None = None

    def update(self, now_s: float, level_dbfs: float | None) -> float:
        """Record the latest level and return how many seconds the track has been silent (0 when it is not)."""
        is_silent = level_dbfs is None or level_dbfs <= self._threshold_dbfs
        if not is_silent:
            self._silent_since_s = None
            return 0.0
        if self._silent_since_s is None:
            self._silent_since_s = now_s
        return now_s - self._silent_since_s
