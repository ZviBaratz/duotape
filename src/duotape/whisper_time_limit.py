"""The time limit of each whisper.cpp run in the automatic transcription, and the words that report one reached.

Transcripts are made one at a time, so a whisper.cpp run that hangs would hold up every later one for good. Each run
of the automatic transcription may take four times the length of the audio it transcribes, and never less than 30
minutes. ``duotape transcribe`` typed in a terminal has no limit: Ctrl+C stops it.
"""

from __future__ import annotations

import wave
from pathlib import Path

from duotape.config import SECONDS_PER_MINUTE

__all__ = [
    "WHISPER_TIME_LIMIT_AUDIO_FACTOR",
    "WHISPER_TIME_LIMIT_FLOOR_S",
    "describe_duration",
    "read_audio_duration_s",
    "whisper_time_limit_s",
]

MINUTES_PER_HOUR = 60
# A run may take this many times the length of its audio.
WHISPER_TIME_LIMIT_AUDIO_FACTOR = 4
# ...and never less than this, so a short recording is not stopped while whisper.cpp loads its model.
WHISPER_TIME_LIMIT_FLOOR_S = 30 * SECONDS_PER_MINUTE
LESS_THAN_A_MINUTE = "less than a minute"
DURATION_PARTS_JOINER = " and "


def whisper_time_limit_s(audio_duration_s: float) -> float:
    """Return how long a whisper.cpp run of the automatic transcription may take, in seconds.

    Parameters
    ----------
    audio_duration_s
        The length of the audio it transcribes, in seconds.

    Returns
    -------
    float
        Four times the audio's length, and at least 30 minutes.
    """
    return max(WHISPER_TIME_LIMIT_AUDIO_FACTOR * audio_duration_s, WHISPER_TIME_LIMIT_FLOOR_S)


def read_audio_duration_s(wav_path: Path) -> float:
    """Return the length of a WAV, in seconds: its frame count over its frame rate, from its header.

    Parameters
    ----------
    wav_path
        The WAV, such as the 16 kHz mono one ``extract_speaker_audio`` writes for whisper.cpp.

    Returns
    -------
    float
        Its length in seconds.

    Raises
    ------
    wave.Error
        If the file is not a WAV the ``wave`` module reads.
    EOFError
        If the file ends before its header does.
    OSError
        If the file cannot be read.
    """
    with wave.open(str(wav_path), "rb") as wav_file:
        return wav_file.getnframes() / wav_file.getframerate()


def describe_duration(duration_s: float) -> str:
    """Word a duration in whole minutes and hours, such as "40 minutes" or "8 hours and 20 minutes".

    Parameters
    ----------
    duration_s
        The duration, in seconds; it is rounded to the nearest minute, half a minute up.

    Returns
    -------
    str
        "less than a minute" under half a minute; else its hours and minutes, each left out when it is 0.
    """
    # int(x + 0.5) rounds half up, where round() would round half to even ("2.5 minutes" to 2).
    total_minutes = int(duration_s / SECONDS_PER_MINUTE + 0.5)
    if total_minutes == 0:
        return LESS_THAN_A_MINUTE
    hours, minutes = divmod(total_minutes, MINUTES_PER_HOUR)
    worded_parts = [_count_of(hours, "hour"), _count_of(minutes, "minute")]
    return DURATION_PARTS_JOINER.join(part for part in worded_parts if part)


def _count_of(count: int, unit: str) -> str:
    """Return "1 hour" or "2 hours" for a unit's count, and an empty string for 0."""
    if count == 0:
        return ""
    plural_ending = "" if count == 1 else "s"
    return f"{count} {unit}{plural_ending}"
