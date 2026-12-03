from __future__ import annotations

import stat
import subprocess
from pathlib import Path

import pytest

from conftest import act_like_a_fat_drive
from duotape import audio_recorder
from duotape.audio_recorder import AudioRecorder, AudioRecordingPlan, build_ffmpeg_command
from system_requirements import needs_ffmpeg

BLUEZ_MONITOR = "bluez_output.AA:BB:CC:DD:EE:FF.monitor"
BLUEZ_INPUT = "bluez_input.AA:BB:CC:DD:EE:FF"
# The descriptor ffmpeg writes the recording through; any number serves for building the command.
OUTPUT_DESCRIPTOR = 7


def make_plan(tmp_path: Path) -> AudioRecordingPlan:
    return AudioRecordingPlan(
        output_file=tmp_path / "meeting.mka",
        speaker_monitor=BLUEZ_MONITOR,
        microphone=BLUEZ_INPUT,
        their_levels_file=tmp_path / "levels-them.log",
        my_levels_file=tmp_path / "levels-me.log",
    )


def test_ffmpeg_command_keeps_bluez_names(tmp_path: Path) -> None:
    command = build_ffmpeg_command(make_plan(tmp_path), OUTPUT_DESCRIPTOR)
    input_names = [command[index + 1] for index, argument in enumerate(command) if argument == "-i"]
    assert input_names == [BLUEZ_MONITOR, BLUEZ_INPUT]


def test_the_microphone_keeps_its_clock_relative_to_the_far_side(tmp_path: Path) -> None:
    # ffmpeg starts each input at zero on its own, which drops the time between opening the two: live, the microphone
    # heard the far side 0.3 s before the far side's own track did, an echo in the listening copy. -isync, an input
    # option, keeps the microphone's wall-clock timestamps relative to the far side's.
    command = build_ffmpeg_command(make_plan(tmp_path), OUTPUT_DESCRIPTOR)
    first_input_end = command.index("-i")
    microphone_input_options = command[first_input_end + 2 : command.index("-i", first_input_end + 1)]
    assert "-isync" not in command[:first_input_end]
    sync_index = microphone_input_options.index("-isync")
    assert microphone_input_options[sync_index + 1] == "0"


def test_two_independent_filter_graphs(tmp_path: Path) -> None:
    command = build_ffmpeg_command(make_plan(tmp_path), OUTPUT_DESCRIPTOR)
    assert command.count("-filter_complex") == 2
    first_graph = command[command.index("-filter_complex") + 1]
    assert first_graph.startswith("[0:a]") and "[1:a]" not in first_graph
    assert str(tmp_path / "levels-them.log") in first_graph


def test_stream_titles_and_codec(tmp_path: Path) -> None:
    command = build_ffmpeg_command(make_plan(tmp_path), OUTPUT_DESCRIPTOR)
    assert "title=Them" in command and "title=Me" in command
    codec_index = command.index("-c:a")
    assert command[codec_index + 1] == "flac"
    assert command[-5:] == ["-f", "matroska", "-fd", str(OUTPUT_DESCRIPTOR), "fd:"]
    assert "-nostdin" in command


def test_levels_path_with_colon_is_escaped_for_filter(tmp_path: Path) -> None:
    plan = make_plan(tmp_path)
    plan = AudioRecordingPlan(
        plan.output_file,
        plan.speaker_monitor,
        plan.microphone,
        tmp_path / "a:b" / "levels-them.log",
        plan.my_levels_file,
    )
    first_graph = build_ffmpeg_command(plan, OUTPUT_DESCRIPTOR)[
        build_ffmpeg_command(plan, OUTPUT_DESCRIPTOR).index("-filter_complex") + 1
    ]
    assert "a\\\\:b" in first_graph or "a\\:b" in first_graph


@needs_ffmpeg
def test_count_audio_streams_on_real_file(tmp_path: Path) -> None:

    from duotape.audio_recorder import count_audio_streams

    two_stream_file = tmp_path / "two.mka"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.2", "-f", "lavfi", "-i", "sine=duration=0.2",
         "-map", "0:a", "-map", "1:a", "-c:a", "flac", str(two_stream_file)],
        check=True,
    )  # fmt: skip
    assert count_audio_streams(two_stream_file) == 2
    assert count_audio_streams(tmp_path / "absent.mka") == 0


def test_levels_are_written_as_they_happen(tmp_path: Path) -> None:
    # Without direct=1, ffmpeg buffers the levels file until it exits, so the live watchdog reads nothing and
    # reports a dead microphone (seen in the 2026-11-24 Meet test).
    command = build_ffmpeg_command(make_plan(tmp_path), OUTPUT_DESCRIPTOR)
    filter_graphs = [command[index + 1] for index, argument in enumerate(command) if argument == "-filter_complex"]
    assert all(":direct=1" in filter_graph for filter_graph in filter_graphs)


def test_log_tail_returns_the_last_lines_of_the_recorder_log(tmp_path: Path) -> None:
    from duotape.audio_recorder import LOG_TAIL_LINES, AudioRecorder

    log_file = tmp_path / ".ffmpeg.log"
    recorder = AudioRecorder(make_plan(tmp_path), log_file)
    assert recorder.log_tail() == ""  # no log yet
    log_file.write_text("\n".join(f"line {number}" for number in range(1, 21)) + "\n", encoding="utf-8")
    tail_lines = recorder.log_tail().splitlines()
    assert len(tail_lines) == LOG_TAIL_LINES
    assert tail_lines[-1] == "line 20"


class ProcessThatRunsNothing:
    """Stands in for ffmpeg, so the test records nothing."""

    def __init__(self, command: list[str], **_options: object) -> None:
        self.args = command
        self.pid = 4242


def test_the_recorder_starts_where_chmod_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Its log sits in the meeting folder, which may be on a FAT stick.
    monkeypatch.setattr(audio_recorder.subprocess, "Popen", ProcessThatRunsNothing)
    act_like_a_fat_drive(monkeypatch)
    log_file = tmp_path / "meeting.ffmpeg.log"
    recorder = AudioRecorder(make_plan(tmp_path), log_file)
    recorder.start()
    assert recorder.pid == 4242
    assert stat.S_IMODE(log_file.stat().st_mode) == 0o600
