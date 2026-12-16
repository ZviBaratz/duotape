"""No meeting title, and no path that holds it, in any process's arguments.

Every local user can read a process's arguments (/proc/PID/cmdline); its open files, working folder and environment
are its owner's alone. So duotape hands its processes the title and the meeting's files through owner-only request
files and inherited file descriptors.
"""

from __future__ import annotations

import os
import stat
import subprocess
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest

from duotape import audio_recorder
from duotape.audio_recorder import AudioRecorder, AudioRecordingPlan, build_ffmpeg_command, count_audio_streams
from duotape.button_notice import ButtonNotice
from duotape.config import Settings, TranscriberSettings
from duotape.listening_copy import write_listening_copy
from duotape.listening_copy_job import ListeningCopyJob, launch_listening_copy_unit
from duotape.notifications import Urgency
from duotape.package_data import ICON_APP
from duotape.runtime_paths import RuntimePaths
from duotape.transcription import transcribe_recording
from duotape.transcription_job import launch_transcription_unit
from fakes import FAKE_LAUNCHER as LAUNCHER
from system_requirements import needs_ffmpeg

TITLE = "Board call"
SLUG = "board-call"
MEETING_FOLDER_NAME = f"2026-11-26_1000_{SLUG}"
OUTPUT_DESCRIPTOR = 7


def holds_the_meeting(argument: str) -> bool:
    return SLUG in argument or TITLE in argument


class CommandLog:
    """The commands started through subprocess.Popen (which subprocess.run uses too), each with its working folder."""

    def __init__(self) -> None:
        self.runs: list[tuple[list[str], object]] = []

    def note(self, command: Sequence[object], options: dict[str, Any]) -> None:
        """Note a command and its working folder, before it is run for real."""
        self.runs.append(([str(argument) for argument in command], options.get("cwd")))


@pytest.fixture
def command_log(monkeypatch: pytest.MonkeyPatch) -> CommandLog:
    log = CommandLog()
    real_popen = subprocess.Popen

    class LoggedPopen(real_popen):  # type: ignore[misc, valid-type]
        def __init__(self, command: Sequence[str | os.PathLike[str]], *arguments: Any, **options: Any) -> None:
            log.note(command, options)
            super().__init__(command, *arguments, **options)

    monkeypatch.setattr(subprocess, "Popen", LoggedPopen)
    return log


@pytest.fixture
def meeting_folder(tmp_path: Path) -> Path:
    folder = tmp_path / "Recordings" / MEETING_FOLDER_NAME
    folder.mkdir(parents=True, mode=0o700)
    return folder


def make_plan(meeting_folder: Path, runtime_dir: Path) -> AudioRecordingPlan:
    return AudioRecordingPlan(
        output_file=meeting_folder / f"{MEETING_FOLDER_NAME}.mka",
        speaker_monitor="alsa_output.pci-0000_00_1f.3.analog-stereo.monitor",
        microphone="alsa_input.pci-0000_00_1f.3.analog-stereo",
        their_levels_file=runtime_dir / "levels-them.log",
        my_levels_file=runtime_dir / "levels-me.log",
    )


def test_the_recorders_arguments_hold_no_meeting_path(meeting_folder: Path, tmp_path: Path) -> None:
    command = build_ffmpeg_command(make_plan(meeting_folder, tmp_path / "runtime"), OUTPUT_DESCRIPTOR)
    assert not any(holds_the_meeting(argument) for argument in command)
    assert command[-5:] == ["-f", "matroska", "-fd", str(OUTPUT_DESCRIPTOR), "fd:"]


class ProcessThatRunsNothing:
    """Stands in for ffmpeg, noting its command and the descriptors it inherits."""

    started: list[tuple[list[str], tuple[int, ...]]] = []

    def __init__(self, command: list[str], *, pass_fds: tuple[int, ...] = (), **_options: object) -> None:
        self.args = command
        self.pid = 4242
        ProcessThatRunsNothing.started.append((command, tuple(pass_fds)))


def test_the_recorder_writes_through_an_inherited_descriptor(
    meeting_folder: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(audio_recorder.subprocess, "Popen", ProcessThatRunsNothing)
    ProcessThatRunsNothing.started.clear()
    plan = make_plan(meeting_folder, tmp_path / "runtime")
    AudioRecorder(plan, meeting_folder / ".ffmpeg.log").start()
    ((command, inherited_descriptors),) = ProcessThatRunsNothing.started
    output_descriptor = int(command[command.index("-fd") + 1])
    assert inherited_descriptors == (output_descriptor,)
    assert not any(holds_the_meeting(argument) for argument in command)
    # The file exists, owner-only, before ffmpeg writes a byte; the parent's copy of the descriptor is closed.
    assert stat.S_IMODE(plan.output_file.stat().st_mode) == 0o600
    with pytest.raises(OSError):
        os.fstat(output_descriptor)


def make_two_track_recording(meeting_folder: Path) -> Path:
    recording = meeting_folder / f"{MEETING_FOLDER_NAME}.mka"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=duration=0.3", "-f", "lavfi", "-i", "sine=duration=0.3",
         "-map", "0:a", "-map", "1:a", "-c:a", "flac", "-metadata:s:a:0", "title=Them", "-metadata:s:a:1", "title=Me",
         str(recording)],
        check=True,
    )  # fmt: skip
    return recording


@needs_ffmpeg
def test_the_stream_count_is_read_through_a_descriptor(meeting_folder: Path, command_log: CommandLog) -> None:
    recording = make_two_track_recording(meeting_folder)
    command_log.runs.clear()
    assert count_audio_streams(recording) == 2
    ((probe_command, _cwd),) = command_log.runs
    assert not any(holds_the_meeting(argument) for argument in probe_command)


# Writes an empty transcript where whisper-cli would, named by its -of argument.
FAKE_WHISPER_SCRIPT = """#!/bin/sh
output_base=""
while [ $# -gt 0 ]; do
    if [ "$1" = "-of" ]; then output_base="$2"; fi
    shift
done
printf '{"transcription": []}' > "$output_base.json"
"""


def make_fake_transcriber(tmp_path: Path) -> TranscriberSettings:
    home = tmp_path / "whisper"
    (home / "models").mkdir(parents=True)
    whisper_cli = home / "whisper-cli"
    whisper_cli.write_text(FAKE_WHISPER_SCRIPT, encoding="utf-8")
    whisper_cli.chmod(0o700)
    vad_model = home / "models" / "vad.bin"
    default_model = home / "models" / "model.bin"
    vad_model.write_bytes(b"vad")
    default_model.write_bytes(b"model")
    return TranscriberSettings(
        whisper_cli=whisper_cli, library_dir=home, vad_model=vad_model, default_model=default_model
    )


@needs_ffmpeg
def test_the_transcription_runs_nothing_whose_arguments_hold_the_meeting(
    meeting_folder: Path, tmp_path: Path, command_log: CommandLog
) -> None:
    recording = make_two_track_recording(meeting_folder)
    settings = Settings(transcriber=make_fake_transcriber(tmp_path))
    command_log.runs.clear()
    transcript_path = transcribe_recording(recording, "en", settings)
    assert transcript_path.parent == meeting_folder
    programs = [Path(command[0]).name for command, _cwd in command_log.runs]
    assert programs == ["ffprobe", "ffmpeg", "whisper-cli", "ffmpeg", "whisper-cli"]
    for command, _cwd in command_log.runs:
        assert not any(holds_the_meeting(argument) for argument in command), command
    # whisper-cli finds its files through its working folder, which only its owner can read.
    whisper_folders = [Path(str(cwd)) for command, cwd in command_log.runs if command[0].endswith("whisper-cli")]
    assert all(folder.parent == meeting_folder for folder in whisper_folders)


@needs_ffmpeg
def test_the_listening_copy_runs_nothing_whose_arguments_hold_the_meeting(
    meeting_folder: Path, command_log: CommandLog
) -> None:
    recording = make_two_track_recording(meeting_folder)
    command_log.runs.clear()
    copy = write_listening_copy(recording)
    assert copy.parent == meeting_folder
    ((command, _cwd),) = command_log.runs
    assert Path(command[0]).name == "ffmpeg"
    assert not any(holds_the_meeting(argument) for argument in command), command


def test_no_job_units_name_holds_the_meeting(meeting_folder: Path, tmp_path: Path) -> None:
    # Every local user can read which unit a process runs in (its cgroup), as they can read its arguments.
    paths = RuntimePaths(tmp_path / "runtime")
    paths.root.mkdir(mode=0o700)
    recording = meeting_folder / f"{MEETING_FOLDER_NAME}.mka"
    saved_notice = ButtonNotice(f"Saved: {TITLE}", str(meeting_folder), ICON_APP, Urgency.NORMAL, replaces_id=7)
    started_units: list[str] = []

    def note_the_unit(unit: str, command: Sequence[str], **_options: object) -> None:
        started_units.append(unit)

    launch_transcription_unit(recording, "en", paths=paths, launcher=LAUNCHER, environment={}, start_unit=note_the_unit)
    launch_listening_copy_unit(
        ListeningCopyJob(recording, meeting_folder, saved_notice),
        paths=paths,
        launcher=LAUNCHER,
        environment={},
        start_unit=note_the_unit,
    )
    assert len(started_units) == 2
    assert not any(holds_the_meeting(unit) for unit in started_units), started_units


def test_the_catch_up_units_arguments_hold_no_path_of_a_meeting(tmp_path: Path) -> None:
    from duotape.catch_up_unit import build_catch_up_run_command, start_catch_up_unit

    started_commands: list[Sequence[str]] = []

    def note_the_command(unit: str, command: Sequence[str], **_options: object) -> None:
        started_commands.append(command)

    start_catch_up_unit(LAUNCHER, {}, start_unit=note_the_command)
    (command,) = started_commands
    assert command == [str(LAUNCHER), "_catch-up"]
    run_command = build_catch_up_run_command(LAUNCHER, {"DUOTAPE_CONFIG": str(tmp_path / "config.toml")})
    assert not any(holds_the_meeting(argument) for argument in run_command), run_command
    assert run_command[-3:] == ["--", str(LAUNCHER), "_catch-up"]
