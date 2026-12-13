"""Fakes for the tests of whisper.cpp's time limit: silent WAVs of a chosen length, and the steps around whisper.cpp."""

from __future__ import annotations

import subprocess
import wave
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from duotape import transcription
from duotape.transcription import SpeakerTrack, StreamInfo

# A low frame rate keeps a WAV of hours small: its length is its frame count over its frame rate, whatever the rate.
SILENT_WAV_FRAME_RATE_HZ = 100
SILENT_WAV_SAMPLE_WIDTH_BYTES = 2
SILENT_WAV_CHANNELS = 1
WHISPER_OUTPUT_OPTION = "-of"
EMPTY_WHISPER_OUTPUT = '{"transcription": []}'
# What an older Python's TimeoutExpired can carry for its timeout: the time that was left, not the limit.
TIME_LEFT_AT_THE_LIMIT_S = 0.5
# What whisper.cpp was asked to transcribe, by run: the command, and its time limit in seconds (None: no limit).
WhisperRunNotes = list[tuple[Sequence[str], float | None]]


def write_silent_wav(wav_path: Path, duration_s: float) -> None:
    """Write a mono WAV of silence that lasts ``duration_s`` seconds, to a whole frame.

    Parameters
    ----------
    wav_path
        Where to write it.
    duration_s
        Its length in seconds.
    """
    frame_count = round(duration_s * SILENT_WAV_FRAME_RATE_HZ)
    with wave.open(str(wav_path), "wb") as wav_file:
        wav_file.setnchannels(SILENT_WAV_CHANNELS)
        wav_file.setsampwidth(SILENT_WAV_SAMPLE_WIDTH_BYTES)
        wav_file.setframerate(SILENT_WAV_FRAME_RATE_HZ)
        wav_file.writeframes(bytes(frame_count * SILENT_WAV_SAMPLE_WIDTH_BYTES * SILENT_WAV_CHANNELS))


def fake_the_steps_before_whisper(
    monkeypatch: pytest.MonkeyPatch, model_path: Path, audio_durations_s: dict[str, float]
) -> None:
    """Replace the prerequisite check, ffprobe and ffmpeg: each side's WAV is silence of the length given for its label.

    Parameters
    ----------
    monkeypatch
        The test's monkeypatch.
    model_path
        The model the prerequisite check returns.
    audio_durations_s
        Each side's audio length in seconds, by its label ("Me", "Them").
    """

    def write_the_wav(_recording: Path, track: SpeakerTrack, wav_path: Path) -> None:
        write_silent_wav(wav_path, audio_durations_s[track.label])

    two_titled_streams = [StreamInfo(1, "Them"), StreamInfo(1, "Me")]
    monkeypatch.setattr(transcription, "check_prerequisites", lambda *_arguments: model_path)
    monkeypatch.setattr(transcription, "read_stream_layout", lambda _recording: two_titled_streams)
    monkeypatch.setattr(transcription, "extract_speaker_audio", write_the_wav)


def whisper_that_finishes(noted_runs: WhisperRunNotes) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Return a stand-in for ``run_with_time_limit`` that notes each run and writes an empty transcript at once."""

    def finish(
        command: Sequence[str], *, time_limit_s: float | None, cwd: Path, **_options: object
    ) -> subprocess.CompletedProcess[str]:
        noted_runs.append((command, time_limit_s))
        output_base = command[command.index(WHISPER_OUTPUT_OPTION) + 1]
        (Path(cwd) / f"{output_base}.json").write_text(EMPTY_WHISPER_OUTPUT, encoding="utf-8")
        return subprocess.CompletedProcess(command, 0, "", "")

    return finish


def whisper_that_reaches_its_limit(noted_runs: WhisperRunNotes) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Return a stand-in for ``run_with_time_limit`` that notes each run and reports it stopped at its time limit.

    Its TimeoutExpired carries the time that was left, as an older Python's can: the limit reported is the caller's.
    """

    def reach_the_limit(
        command: Sequence[str], *, time_limit_s: float | None, **_options: object
    ) -> subprocess.CompletedProcess[str]:
        noted_runs.append((command, time_limit_s))
        assert time_limit_s is not None, "a run without a time limit cannot reach it"
        raise subprocess.TimeoutExpired(list(command), TIME_LEFT_AT_THE_LIMIT_S)

    return reach_the_limit
