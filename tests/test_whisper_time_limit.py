"""whisper.cpp's time limit: four times its audio's length, at least 30 minutes, and how those lengths are worded."""

from __future__ import annotations

import subprocess
import wave
from pathlib import Path

import pytest

from duotape.whisper_time_limit import describe_duration, read_audio_duration_s, whisper_time_limit_s
from system_requirements import needs_ffmpeg
from whisper_fakes import write_silent_wav

MINUTE_S = 60
HOUR_S = 60 * MINUTE_S


@pytest.mark.parametrize(
    ("audio_duration_s", "expected_limit_s"),
    [
        (10 * MINUTE_S, 40 * MINUTE_S),  # four times the audio
        (2 * HOUR_S, 8 * HOUR_S),
        (7.5 * MINUTE_S, 30 * MINUTE_S),  # four times the audio is the floor itself
        (7 * MINUTE_S, 30 * MINUTE_S),  # below the floor: the floor
        (0, 30 * MINUTE_S),
    ],
)
def test_the_limit_is_four_times_the_audio_and_never_less_than_half_an_hour(
    audio_duration_s: float, expected_limit_s: float
) -> None:
    assert whisper_time_limit_s(audio_duration_s) == expected_limit_s


@pytest.mark.parametrize(
    ("duration_s", "expected_words"),
    [
        (0, "less than a minute"),
        (29.9, "less than a minute"),
        (30, "1 minute"),
        (MINUTE_S, "1 minute"),
        (89, "1 minute"),
        (90, "2 minutes"),
        (10 * MINUTE_S, "10 minutes"),
        (40 * MINUTE_S, "40 minutes"),
        (HOUR_S - 1, "1 hour"),  # rounded to whole minutes first
        (HOUR_S, "1 hour"),
        (HOUR_S + MINUTE_S, "1 hour and 1 minute"),
        (2 * HOUR_S, "2 hours"),
        (8 * HOUR_S + 20 * MINUTE_S, "8 hours and 20 minutes"),
    ],
)
def test_a_duration_is_worded_in_whole_minutes_and_hours(duration_s: float, expected_words: str) -> None:
    assert describe_duration(duration_s) == expected_words


def test_the_audio_duration_is_its_frame_count_over_its_frame_rate(tmp_path: Path) -> None:
    wav_path = tmp_path / "track0.wav"
    write_silent_wav(wav_path, 10 * MINUTE_S)
    assert read_audio_duration_s(wav_path) == 10 * MINUTE_S


@needs_ffmpeg
def test_the_duration_of_a_wav_written_by_ffmpeg_is_read(tmp_path: Path) -> None:
    # The WAV extract_speaker_audio has ffmpeg write: 16 kHz mono, as whisper.cpp reads it.
    wav_path = tmp_path / "track0.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.5", "-ac", "1", "-ar", "16000", str(wav_path)],
        check=True,
    )
    assert read_audio_duration_s(wav_path) == pytest.approx(0.5)


def test_a_file_that_is_not_a_wav_cannot_be_read(tmp_path: Path) -> None:
    not_a_wav = tmp_path / "track0.wav"
    not_a_wav.write_bytes(b"not a wav")
    with pytest.raises(wave.Error):
        read_audio_duration_s(not_a_wav)
