from __future__ import annotations

import logging
import re
import time
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from duotape import transcription
from duotape.config import Settings, TranscriberSettings
from duotape.transcript_text import (
    Segment,
    collapse_repetition_loops,
    join_turns,
    mark_speaker_bleed,
    read_whisper_segments,
    render_transcript,
)
from duotape.transcription import (
    GAP_PRESERVING_RESAMPLE,
    StreamInfo,
    TranscriptionError,
    check_prerequisites,
    choose_speaker_tracks,
    default_transcript_path,
    missing_transcriber_files,
    run_whisper,
    transcribe_recording,
    whisper_supports_vad,
)
from system_requirements import needs_ffmpeg
from whisper_fakes import (
    WhisperRunNotes,
    fake_the_steps_before_whisper,
    whisper_that_finishes,
    whisper_that_reaches_its_limit,
    write_silent_wav,
)

ME, THEM = "Me", "Them"
TEN_MINUTES_S = 10 * 60
FORTY_MINUTES_S = 40 * 60
HALF_AN_HOUR_S = 30 * 60
TEN_MINUTE_STOP_MESSAGE = (
    "whisper.cpp was still working after 40 minutes on 10 minutes of audio, so it was stopped. "
    "To try again without a time limit, run duotape transcribe on the recording."
)
TRANSCRIPTION_LOGGER = "duotape.transcription"
# Small enough to keep the test well under a second, large enough for the fake whisper-cli to start under load.
TINY_TIME_LIMIT_S = 0.3
SLOWEST_STOP_S = 5.0


def track_arguments(tracks: list, label: str) -> tuple[str, ...]:
    return next(track.ffmpeg_arguments for track in tracks if track.label == label)


def test_layout_duotape_mka_by_title() -> None:
    tracks = choose_speaker_tracks([StreamInfo(1, "Me"), StreamInfo(1, "Them")], ME, THEM)
    assert track_arguments(tracks, ME)[:2] == ("-map", "0:a:0")
    assert track_arguments(tracks, THEM)[:2] == ("-map", "0:a:1")


def test_layout_duotape_mka_without_titles_uses_order() -> None:
    tracks = choose_speaker_tracks([StreamInfo(1, ""), StreamInfo(1, "")], ME, THEM)
    assert track_arguments(tracks, THEM)[:2] == ("-map", "0:a:0")
    assert track_arguments(tracks, ME)[:2] == ("-map", "0:a:1")


def test_layout_stereo_left_far_side_right_microphone() -> None:
    tracks = choose_speaker_tracks([StreamInfo(2, "")], ME, THEM)
    my_filter = track_arguments(tracks, ME)[-1]
    their_filter = track_arguments(tracks, THEM)[-1]
    assert my_filter == f"pan=mono|c0=c1,{GAP_PRESERVING_RESAMPLE}"
    assert their_filter == f"pan=mono|c0=c0,{GAP_PRESERVING_RESAMPLE}"


def test_layout_obs_three_tracks() -> None:
    tracks = choose_speaker_tracks([StreamInfo(2, ""), StreamInfo(2, ""), StreamInfo(2, "")], ME, THEM)
    assert track_arguments(tracks, ME)[:2] == ("-map", "0:a:1")
    assert track_arguments(tracks, THEM)[:2] == ("-map", "0:a:2")
    assert track_arguments(tracks, ME)[-1] == GAP_PRESERVING_RESAMPLE


def test_layout_rejects_single_mono() -> None:
    with pytest.raises(TranscriptionError, match="1 audio stream") as error_info:
        choose_speaker_tracks([StreamInfo(1, "")], ME, THEM)
    assert "a stereo file (left = the other side, right = you)" in str(error_info.value)


def test_bleed_marked_not_removed() -> None:
    segments = [Segment(0.0, 3.0, THEM, "We ship on Friday."), Segment(1.0, 3.0, ME, "we ship on friday")]
    marked = mark_speaker_bleed(segments, ME, THEM)
    assert len(marked) == 2
    assert marked[1].text.startswith("*(echo?)*")
    assert marked[0].text == "We ship on Friday."


def test_bleed_ignores_non_overlapping() -> None:
    segments = [Segment(0.0, 3.0, THEM, "we ship on friday"), Segment(10.0, 12.0, ME, "we ship on friday")]
    assert mark_speaker_bleed(segments, ME, THEM)[1].text == "we ship on friday"


def test_bleed_ignores_different_words() -> None:
    segments = [Segment(0.0, 3.0, THEM, "we ship on friday"), Segment(1.0, 3.0, ME, "sounds good to me")]
    assert mark_speaker_bleed(segments, ME, THEM)[1].text == "sounds good to me"


def test_a_repeated_word_loop_collapses_to_one_word_and_its_count() -> None:
    assert collapse_repetition_loops("testing testing testing testing testing") == "testing [×5]"


def test_join_turns_interleaves_by_time() -> None:
    segments = [
        Segment(0.0, 1.0, ME, "Hi."),
        Segment(1.5, 2.0, ME, "Can you hear me?"),
        Segment(2.5, 3.0, THEM, "Yes."),
    ]
    turns = join_turns(segments)
    assert [(turn.speaker, turn.text) for turn in turns] == [(ME, "Hi. Can you hear me?"), (THEM, "Yes.")]


def test_render_with_no_segments_still_writes_header() -> None:
    transcript = render_transcript(Path("/r/x.mka"), "en", "model.bin", [], ME, THEM)
    assert transcript.startswith("# Transcript: x")
    assert "**Me** is the microphone" in transcript
    assert "[00:00]" not in transcript


def test_each_turn_is_rendered_with_its_time_and_speaker() -> None:
    transcript = render_transcript(Path("/r/x.mka"), "en", "model.bin", [Segment(65.0, 66.0, THEM, "Hello.")], ME, THEM)
    assert "[01:05] **Them:** Hello." in transcript


def test_the_default_transcript_path_replaces_only_the_suffix() -> None:
    folder = Path("/r/2026-11-24_1400_x")
    assert default_transcript_path(folder / "2026-11-24_1400_x.mka") == folder / "2026-11-24_1400_x_transcript.md"
    # Nothing but the suffix is dropped: a stem that happens to end in "_audio" keeps it.
    assert default_transcript_path(Path("/r/call_audio.mka")) == Path("/r/call_audio_transcript.md")


def make_transcriber_files(home: Path) -> TranscriberSettings:
    """Create whisper-cli, the VAD model and the multilingual model under ``home``; return their settings."""
    transcriber = TranscriberSettings.under(home)
    for required_file in (transcriber.whisper_cli, transcriber.vad_model, transcriber.default_model):
        required_file.parent.mkdir(parents=True, exist_ok=True)
        required_file.write_text("x", encoding="utf-8")
    return transcriber


@needs_ffmpeg
def test_a_language_without_its_own_model_is_transcribed_with_the_default_model(tmp_path: Path) -> None:
    transcriber = make_transcriber_files(tmp_path)
    assert check_prerequisites(transcriber, "fr") == transcriber.default_model


def test_a_missing_per_language_model_is_an_error_not_a_fallback(tmp_path: Path) -> None:
    missing_model = tmp_path / "models" / "fine-tuned-he.bin"
    transcriber = replace(make_transcriber_files(tmp_path), models={"he": missing_model})
    with pytest.raises(TranscriptionError, match="fine-tuned-he.bin"):
        check_prerequisites(transcriber, "he")


def test_missing_transcriber_files_names_the_language_model(tmp_path: Path) -> None:
    german_model = tmp_path / "models" / "fine-tuned-de.bin"
    transcriber = replace(make_transcriber_files(tmp_path), models={"de": german_model})
    assert missing_transcriber_files(transcriber, "de") == [german_model]
    assert missing_transcriber_files(transcriber, "en") == []


def test_an_unrunnable_whisper_binary_is_a_transcription_error(tmp_path: Path) -> None:
    # The binary exists (so the prerequisite check passes) but cannot be executed. The OSError used to end the
    # unattended transcription job with a traceback and no "Transcription failed" notification.
    whisper_cli = tmp_path / "whisper-cli"
    whisper_cli.write_text("not a program", encoding="utf-8")
    whisper_cli.chmod(0o644)
    transcriber = TranscriberSettings(whisper_cli, tmp_path, tmp_path / "vad.bin", tmp_path / "model.bin")
    with pytest.raises(TranscriptionError, match="whisper.cpp could not be run"):
        run_whisper_on_ten_minutes(transcriber, tmp_path)


def test_unreadable_whisper_output_is_a_transcription_error(tmp_path: Path) -> None:
    truncated_output = tmp_path / "truncated.json"
    truncated_output.write_text('{"transcription": [', encoding="utf-8")
    with pytest.raises(TranscriptionError, match="whisper.cpp's output"):
        read_whisper_segments(truncated_output, ME)
    output_without_timing = tmp_path / "untimed.json"
    output_without_timing.write_text('{"transcription": [{"text": "hello"}]}', encoding="utf-8")
    with pytest.raises(TranscriptionError, match="whisper.cpp's output"):
        read_whisper_segments(output_without_timing, ME)


def test_whisper_output_with_a_broken_character_is_still_read(tmp_path: Path) -> None:
    # One byte of a multi-byte character cut off by the model must not cost the whole transcript.
    output_with_a_broken_character = tmp_path / "broken.json"
    output_with_a_broken_character.write_bytes(
        b'{"transcription": [{"text": "caf\xc3 au lait", "offsets": {"from": 0, "to": 1500}}]}'
    )
    segments = read_whisper_segments(output_with_a_broken_character, ME)
    assert len(segments) == 1 and segments[0].text.startswith("caf") and segments[0].end_s == 1.5


USAGE_TEXT = "\nusage: whisper-cli [options] file0 file1 ...\n" + "  -h, --help  show this help message and exit\n" * 60


def make_fake_whisper(tmp_path: Path, script_body: str) -> TranscriberSettings:
    whisper_cli = tmp_path / "whisper-cli"
    whisper_cli.write_text(f"#!/bin/sh\n{script_body}\n", encoding="utf-8")
    whisper_cli.chmod(0o700)
    return TranscriberSettings(whisper_cli, tmp_path, tmp_path / "vad.bin", tmp_path / "model.bin")


def run_whisper_on_ten_minutes(
    transcriber: TranscriberSettings, work_dir: Path, time_limit_s: float | None = None
) -> Path:
    """Run whisper.cpp on ``track0.wav`` in ``work_dir``, said to hold 10 minutes of audio."""
    return run_whisper(
        transcriber, work_dir / "model.bin", work_dir / "track0.wav", "en", work_dir / "track0",
        audio_duration_s=TEN_MINUTES_S, time_limit_s=time_limit_s,
    )  # fmt: skip


def test_a_whisper_too_old_for_vad_is_named(tmp_path: Path) -> None:
    # An older whisper-cli exits 0 on an unknown option and prints its usage; the error used to quote the end of the
    # usage text, which cut off the one useful line.
    (tmp_path / "usage.txt").write_text(f"error: unknown argument: --vad{USAGE_TEXT}", encoding="utf-8")
    transcriber = make_fake_whisper(tmp_path, f"cat '{tmp_path / 'usage.txt'}' >&2; exit 0")
    with pytest.raises(TranscriptionError, match=r"unknown argument: --vad.*1\.7\.6"):
        run_whisper_on_ten_minutes(transcriber, tmp_path)


def test_whisper_is_asked_whether_it_knows_vad(tmp_path: Path) -> None:
    help_with_vad = make_fake_whisper(tmp_path, "echo '  --vad  enable Voice Activity Detection' >&2")
    assert whisper_supports_vad(help_with_vad) is True


def test_a_whisper_whose_help_lacks_vad_is_too_old(tmp_path: Path) -> None:
    help_without_vad = make_fake_whisper(tmp_path, "echo '  -h, --help  show this help message' >&2")
    assert whisper_supports_vad(help_without_vad) is False


def test_a_whisper_that_cannot_be_run_is_unknown(tmp_path: Path) -> None:
    transcriber = TranscriberSettings(tmp_path / "absent", tmp_path, tmp_path / "vad.bin", tmp_path / "model.bin")
    assert whisper_supports_vad(transcriber) is None


def test_progress_is_reported_for_each_track(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    two_streams = [StreamInfo(1, ""), StreamInfo(1, "")]
    monkeypatch.setattr(transcription, "check_prerequisites", lambda *_arguments: tmp_path / "model.bin")
    monkeypatch.setattr(transcription, "read_stream_layout", lambda _recording: two_streams)
    monkeypatch.setattr(
        transcription, "extract_speaker_audio", lambda _recording, _track, wav_path: write_silent_wav(wav_path, 1.0)
    )
    monkeypatch.setattr(transcription, "run_whisper", lambda *_arguments, **_options: tmp_path / "unused.json")
    monkeypatch.setattr(transcription, "read_whisper_segments", lambda *_arguments: [])
    progress_messages: list[str] = []
    transcribe_recording(recording, "en", Settings(), report_progress=progress_messages.append)
    assert progress_messages == ["transcribing Me (1 of 2)…", "transcribing Them (2 of 2)…", "writing the transcript…"]


def settings_without_a_transcriber(tmp_path: Path) -> Settings:
    """Return settings whose whisper.cpp and models are all absent, so a transcription fails at its first check."""
    transcriber = TranscriberSettings(tmp_path / "absent", tmp_path, tmp_path / "vad.bin", tmp_path / "model.bin")
    return replace(Settings(), transcriber=transcriber)


def test_the_listening_copy_is_refused_with_a_pointer_to_the_mka(tmp_path: Path) -> None:
    listening_copy = tmp_path / "m_mixed.opus"
    listening_copy.write_bytes(b"")
    (tmp_path / "m.mka").write_bytes(b"")
    # The prerequisites are absent too: the refusal must come before they are checked.
    expected = "m_mixed.opus is the listening copy, both sides mixed into one track; transcribe m.mka instead"
    with pytest.raises(TranscriptionError, match=expected):
        transcribe_recording(listening_copy, "en", settings_without_a_transcriber(tmp_path))


def test_a_file_named_like_a_listening_copy_without_its_mka_is_not_refused(tmp_path: Path) -> None:
    # Another tool's "call_mixed.opus" is a recording like any other; the layout check decides what it holds.
    other_tools_recording = tmp_path / "call_mixed.opus"
    other_tools_recording.write_bytes(b"")
    with pytest.raises(TranscriptionError) as raised:
        transcribe_recording(other_tools_recording, "en", settings_without_a_transcriber(tmp_path))
    assert "listening copy" not in str(raised.value)


def test_a_whisper_run_past_its_time_limit_is_stopped_and_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    noted_runs: WhisperRunNotes = []
    monkeypatch.setattr(transcription, "run_with_time_limit", whisper_that_reaches_its_limit(noted_runs))
    transcriber = make_fake_whisper(tmp_path, "exit 0")
    with pytest.raises(TranscriptionError) as raised:
        run_whisper_on_ten_minutes(transcriber, tmp_path, time_limit_s=FORTY_MINUTES_S)
    assert str(raised.value) == TEN_MINUTE_STOP_MESSAGE
    assert [time_limit_s for _command, time_limit_s in noted_runs] == [FORTY_MINUTES_S]


def test_a_hung_whisper_is_ended_at_its_time_limit(tmp_path: Path) -> None:
    # exec, so the process ended is sleep itself and no orphan is left holding the pipes.
    hung_whisper = make_fake_whisper(tmp_path, "exec sleep 60")
    started_s = time.monotonic()
    with pytest.raises(TranscriptionError) as raised:
        run_whisper(
            hung_whisper, tmp_path / "model.bin", tmp_path / "track0.wav", "en", tmp_path / "track0",
            audio_duration_s=1.0, time_limit_s=TINY_TIME_LIMIT_S,
        )  # fmt: skip
    assert time.monotonic() - started_s < SLOWEST_STOP_S
    assert str(raised.value) == (
        "whisper.cpp was still working after less than a minute on less than a minute of audio, so it was stopped. "
        "To try again without a time limit, run duotape transcribe on the recording."
    )


def test_each_whisper_run_says_how_long_it_took_on_how_much_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO, logger=TRANSCRIPTION_LOGGER)
    monkeypatch.setattr(transcription, "run_with_time_limit", whisper_that_finishes([]))
    transcriber = make_fake_whisper(tmp_path, "exit 0")
    run_whisper_on_ten_minutes(transcriber, tmp_path, time_limit_s=FORTY_MINUTES_S)
    run_whisper_on_ten_minutes(transcriber, tmp_path)
    monkeypatch.setattr(transcription, "run_with_time_limit", whisper_that_reaches_its_limit([]))
    with pytest.raises(TranscriptionError):
        run_whisper_on_ten_minutes(transcriber, tmp_path, time_limit_s=FORTY_MINUTES_S)
    messages = [record.getMessage() for record in caplog.records if record.name == TRANSCRIPTION_LOGGER]
    expected_patterns = [
        r"whisper\.cpp exited with status 0 after \d+ s on 600 s of audio \(time limit: 2400 s\)",
        r"whisper\.cpp exited with status 0 after \d+ s on 600 s of audio \(time limit: none\)",
        r"whisper\.cpp was stopped after \d+ s on 600 s of audio, at its time limit of 2400 s",
    ]
    assert len(messages) == len(expected_patterns), messages
    for message, expected_pattern in zip(messages, expected_patterns, strict=True):
        assert re.fullmatch(expected_pattern, message), message
        # Privacy: a log line never names the meeting, its folder or any path.
        assert str(tmp_path) not in message and "track0" not in message


def test_an_automatic_transcription_limits_each_whisper_run_by_its_own_audio(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    # Four times 10 minutes is above the floor; four times 5 minutes is below it.
    fake_the_steps_before_whisper(monkeypatch, tmp_path / "model.bin", {ME: TEN_MINUTES_S, THEM: 5 * 60})
    noted_runs: WhisperRunNotes = []
    monkeypatch.setattr(transcription, "run_with_time_limit", whisper_that_finishes(noted_runs))
    transcribe_recording(recording, "en", Settings(), limit_whisper_time=True)
    # A limited transcription gives every run a limit (a None would still fail the sort).
    time_limits_s = cast("list[float]", [time_limit_s for _command, time_limit_s in noted_runs])
    assert sorted(time_limits_s) == [HALF_AN_HOUR_S, FORTY_MINUTES_S]


def test_a_transcription_typed_in_a_terminal_has_no_time_limit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    fake_the_steps_before_whisper(monkeypatch, tmp_path / "model.bin", {ME: TEN_MINUTES_S, THEM: TEN_MINUTES_S})
    noted_runs: WhisperRunNotes = []
    monkeypatch.setattr(transcription, "run_with_time_limit", whisper_that_finishes(noted_runs))
    transcribe_recording(recording, "en", Settings())
    assert [time_limit_s for _command, time_limit_s in noted_runs] == [None, None]


def test_a_transcription_stopped_at_its_time_limit_removes_its_work_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meeting_folder = tmp_path / "2026-12-13_1000_weekly-sync"
    meeting_folder.mkdir()
    recording = meeting_folder / "weekly-sync.mka"
    recording.write_bytes(b"flac")
    fake_the_steps_before_whisper(monkeypatch, tmp_path / "model.bin", {ME: TEN_MINUTES_S, THEM: TEN_MINUTES_S})
    noted_runs: WhisperRunNotes = []
    monkeypatch.setattr(transcription, "run_with_time_limit", whisper_that_reaches_its_limit(noted_runs))
    with pytest.raises(TranscriptionError) as raised:
        transcribe_recording(recording, "en", Settings(), limit_whisper_time=True)
    assert str(raised.value) == TEN_MINUTE_STOP_MESSAGE
    # The first side's stop ends the transcription: the second side is never started.
    assert len(noted_runs) == 1
    assert sorted(entry.name for entry in meeting_folder.iterdir()) == [recording.name]


def test_audio_whose_length_cannot_be_read_is_a_transcription_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    fake_the_steps_before_whisper(monkeypatch, tmp_path / "model.bin", {ME: TEN_MINUTES_S, THEM: TEN_MINUTES_S})

    def write_a_broken_wav(_recording: Path, _track: object, wav_path: Path) -> None:
        wav_path.write_bytes(b"not a wav")

    monkeypatch.setattr(transcription, "extract_speaker_audio", write_a_broken_wav)
    with pytest.raises(TranscriptionError, match="the length of .*'s audio could not be read"):
        transcribe_recording(recording, "en", Settings(), limit_whisper_time=True)


def test_audio_that_cannot_be_opened_is_reported_without_its_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The message goes to stderr, the unit's journal, where the WAV's path would name the meeting folder.
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    fake_the_steps_before_whisper(monkeypatch, tmp_path / "model.bin", {ME: TEN_MINUTES_S, THEM: TEN_MINUTES_S})
    monkeypatch.setattr(transcription, "extract_speaker_audio", lambda *_arguments: None)
    with pytest.raises(TranscriptionError) as raised:
        transcribe_recording(recording, "en", Settings(), limit_whisper_time=True)
    assert re.fullmatch(r"the length of \w+'s audio could not be read: No such file or directory", str(raised.value))
