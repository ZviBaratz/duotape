"""The listening copy: one small mono Opus file mixing both tracks, so any player can play the meeting."""

from __future__ import annotations

import json
import os
import stat
import subprocess
from pathlib import Path
from typing import Any, NoReturn

import pytest

from duotape.listening_copy import (
    MAX_STDERR_SUMMARY_CHARS,
    ListeningCopyError,
    build_mix_command,
    write_listening_copy,
)
from duotape.recording_folder import is_listening_copy, listening_copy_of
from system_requirements import needs_ffmpeg

RECORDING_NAME = "2026-11-30_1000_board-call.mka"
DURATION_TOLERANCE_SECONDS = 0.1
# What ffmpeg 8.0.1 prints when it was built without libopus.
NO_LIBOPUS_STDERR = """\
[aost#0:0 @ 0x55cf6a7daa80] Unknown encoder 'libopus'
[aost#0:0 @ 0x55cf6a7daa80] Error selecting an encoder
Error opening output file fd:.
Error opening output files: Encoder not found
"""


def run_ffmpeg_to_make(recording: Path, *track_arguments: str) -> None:
    subprocess.run(["ffmpeg", "-v", "error", *track_arguments, str(recording)], check=True)


def describe_with_ffprobe(copy: Path) -> dict[str, Any]:
    probe = subprocess.run(
        ["ffprobe", "-v", "error", "-show_streams", "-show_format", "-of", "json", str(copy)],
        capture_output=True,
        text=True,
        check=True,
    )
    return json.loads(probe.stdout)


@pytest.fixture
def two_track_recording(tmp_path: Path) -> Path:
    folder = tmp_path / "meeting"
    folder.mkdir(mode=0o700)
    recording = folder / RECORDING_NAME
    run_ffmpeg_to_make(
        recording,
        *["-f", "lavfi", "-i", "sine=frequency=440:duration=1", "-f", "lavfi", "-i", "sine=frequency=880:duration=1"],
        *["-map", "0:a", "-map", "1:a", "-c:a", "flac", "-metadata:s:a:0", "title=Them", "-metadata:s:a:1", "title=Me"],
    )
    return recording


@pytest.fixture
def unprobed_recording(tmp_path: Path) -> Path:
    """A file that is never decoded, for tests whose ffmpeg is a stand-in."""
    folder = tmp_path / "meeting"
    folder.mkdir(mode=0o700)
    recording = folder / RECORDING_NAME
    recording.write_bytes(b"not really matroska")
    return recording


def test_the_copy_is_named_after_the_recording() -> None:
    assert listening_copy_of(Path("/r/m/m.mka")) == Path("/r/m/m_mixed.opus")
    assert is_listening_copy(Path("m_mixed.opus"))
    assert not is_listening_copy(Path("m.mka"))


def test_the_mix_command_names_no_file() -> None:
    command = build_mix_command(5, 6)
    assert not any("/" in argument for argument in command)
    assert command[command.index("-fd") : command.index("-fd") + 4] == ["-fd", "5", "-i", "fd:"]
    assert command[-3:] == ["-fd", "6", "fd:"]
    assert {"libopus", "64k", "ogg"} <= set(command)


@needs_ffmpeg
def test_a_copy_is_mono_opus_and_owner_only(two_track_recording: Path) -> None:
    copy = write_listening_copy(two_track_recording)
    assert copy == listening_copy_of(two_track_recording)
    assert stat.S_IMODE(copy.stat().st_mode) == 0o600
    assert not list(copy.parent.glob(".*.part"))
    (stream,) = describe_with_ffprobe(copy)["streams"]
    assert stream["codec_name"] == "opus"
    assert stream["channels"] == 1


@needs_ffmpeg
def test_a_late_track_keeps_its_offset_in_the_copy(tmp_path: Path) -> None:
    recording = tmp_path / RECORDING_NAME
    run_ffmpeg_to_make(
        recording,
        *["-f", "lavfi", "-i", "sine=frequency=440:duration=4"],
        *["-itsoffset", "2", "-f", "lavfi", "-i", "sine=frequency=880:duration=4"],
        *["-map", "0:a", "-map", "1:a", "-c:a", "flac"],
    )
    copy = write_listening_copy(recording)
    duration_seconds = float(describe_with_ffprobe(copy)["format"]["duration"])
    assert duration_seconds == pytest.approx(6.0, abs=DURATION_TOLERANCE_SECONDS)


@needs_ffmpeg
def test_an_existing_copy_is_replaced(two_track_recording: Path) -> None:
    stale_copy = listening_copy_of(two_track_recording)
    stale_copy.write_bytes(b"stale")
    write_listening_copy(two_track_recording)
    assert stale_copy.read_bytes() != b"stale"


def test_a_failed_encode_leaves_no_part_file(unprobed_recording: Path) -> None:
    def failing_run(command: list[str], **_options: object) -> NoReturn:
        raise subprocess.CalledProcessError(1, command, stderr="No space left on device")

    with pytest.raises(ListeningCopyError, match="No space left"):
        write_listening_copy(unprobed_recording, run=failing_run, free_space_gb=lambda _folder: 100)
    assert sorted(path.name for path in unprobed_recording.parent.iterdir()) == [unprobed_recording.name]


def test_a_failed_encode_keeps_the_previous_copy(unprobed_recording: Path) -> None:
    previous_copy = listening_copy_of(unprobed_recording)
    previous_copy.write_bytes(b"previous")

    def failing_run(command: list[str], **_options: object) -> NoReturn:
        raise subprocess.CalledProcessError(1, command, stderr="boom")

    with pytest.raises(ListeningCopyError):
        write_listening_copy(unprobed_recording, run=failing_run, free_space_gb=lambda _folder: 100)
    assert previous_copy.read_bytes() == b"previous"


def test_an_interrupted_encode_leaves_no_part_file(unprobed_recording: Path) -> None:
    def interrupted_run(command: list[str], **_options: object) -> NoReturn:
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        write_listening_copy(unprobed_recording, run=interrupted_run, free_space_gb=lambda _folder: 100)
    assert sorted(path.name for path in unprobed_recording.parent.iterdir()) == [unprobed_recording.name]


def test_the_error_message_names_no_path(unprobed_recording: Path) -> None:
    def failing_run(command: list[str], **_options: object) -> NoReturn:
        stderr = f"Error opening {unprobed_recording}: broken\nmiddle line\nlast line"
        raise subprocess.CalledProcessError(1, command, stderr=stderr)

    with pytest.raises(ListeningCopyError) as raised:
        write_listening_copy(unprobed_recording, run=failing_run, free_space_gb=lambda _folder: 100)
    assert "/" not in str(raised.value)
    assert "last line" in str(raised.value)


def test_an_ffmpeg_that_cannot_start_is_reported_without_a_path(unprobed_recording: Path) -> None:
    def missing_ffmpeg(command: list[str], **_options: object) -> NoReturn:
        raise FileNotFoundError(2, os.strerror(2), "ffmpeg")

    with pytest.raises(ListeningCopyError, match="ffmpeg could not be run"):
        write_listening_copy(unprobed_recording, run=missing_ffmpeg, free_space_gb=lambda _folder: 100)
    assert sorted(path.name for path in unprobed_recording.parent.iterdir()) == [unprobed_recording.name]


def test_low_free_space_skips_the_copy(unprobed_recording: Path) -> None:
    def fail_if_called(*_arguments: object, **_options: object) -> NoReturn:
        raise AssertionError("ffmpeg must not run when the disk is nearly full")

    with pytest.raises(ListeningCopyError, match="1 GB free") as raised:
        write_listening_copy(unprobed_recording, run=fail_if_called, free_space_gb=lambda _folder: 1)
    assert "2 GB" in str(raised.value)
    assert sorted(path.name for path in unprobed_recording.parent.iterdir()) == [unprobed_recording.name]


def test_a_free_space_check_that_fails_is_a_listening_copy_error_without_a_path(unprobed_recording: Path) -> None:
    def fail_to_check(folder: Path) -> int:
        raise FileNotFoundError(2, "No such file or directory", str(folder))

    with pytest.raises(ListeningCopyError) as raised:
        write_listening_copy(unprobed_recording, free_space_gb=fail_to_check)
    assert "No such file or directory" in str(raised.value)
    assert str(unprobed_recording.parent) not in str(raised.value)


def write_into_the_part_file(options: dict[str, Any], contents: bytes) -> None:
    """Write as a stand-in ffmpeg would: through the output descriptor, the last one it inherits."""
    output_descriptor = options["pass_fds"][-1]
    os.write(output_descriptor, contents)


def test_a_folder_renamed_during_the_encode_gets_the_copy_and_no_part_file(unprobed_recording: Path) -> None:
    # The default title is "meeting", so renaming the folder right after "Saved" is likely.
    renamed_folder = unprobed_recording.parent.with_name("renamed-meeting")

    def encode_while_the_folder_is_renamed(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        write_into_the_part_file(options, b"the whole copy")
        unprobed_recording.parent.rename(renamed_folder)
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    write_listening_copy(unprobed_recording, run=encode_while_the_folder_is_renamed, free_space_gb=lambda _folder: 100)
    copy_name = listening_copy_of(unprobed_recording).name
    assert sorted(path.name for path in renamed_folder.iterdir()) == sorted([RECORDING_NAME, copy_name])
    assert (renamed_folder / copy_name).read_bytes() == b"the whole copy"


def test_a_folder_renamed_during_a_failed_encode_keeps_no_part_file(unprobed_recording: Path) -> None:
    renamed_folder = unprobed_recording.parent.with_name("renamed-meeting")

    def fail_after_the_folder_is_renamed(command: list[str], **options: Any) -> NoReturn:
        write_into_the_part_file(options, b"half a copy")
        unprobed_recording.parent.rename(renamed_folder)
        raise subprocess.CalledProcessError(1, command, stderr="Conversion failed!")

    with pytest.raises(ListeningCopyError):
        write_listening_copy(
            unprobed_recording, run=fail_after_the_folder_is_renamed, free_space_gb=lambda _folder: 100
        )
    assert sorted(path.name for path in renamed_folder.iterdir()) == [RECORDING_NAME]


def test_an_ffmpeg_that_writes_nothing_is_an_error_and_keeps_the_previous_copy(unprobed_recording: Path) -> None:
    previous_copy = listening_copy_of(unprobed_recording)
    previous_copy.write_bytes(b"previous")

    def write_nothing(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    with pytest.raises(ListeningCopyError, match="ffmpeg wrote nothing"):
        write_listening_copy(unprobed_recording, run=write_nothing, free_space_gb=lambda _folder: 100)
    assert previous_copy.read_bytes() == b"previous"
    assert sorted(path.name for path in unprobed_recording.parent.iterdir()) == sorted(
        [RECORDING_NAME, previous_copy.name]
    )


def test_a_part_file_that_cannot_be_deleted_does_not_hide_why_the_copy_failed(
    unprobed_recording: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def failing_run(command: list[str], **_options: object) -> NoReturn:
        raise subprocess.CalledProcessError(1, command, stderr="Conversion failed!")

    def refuse_to_delete(path: str, *, dir_fd: int | None = None) -> None:
        raise PermissionError(13, "Permission denied", path)

    monkeypatch.setattr(os, "unlink", refuse_to_delete)
    with pytest.raises(ListeningCopyError, match="Conversion failed!"):
        write_listening_copy(unprobed_recording, run=failing_run, free_space_gb=lambda _folder: 100)
    assert "part file could not be deleted: Permission denied" in caplog.text
    assert str(unprobed_recording.parent) not in caplog.text


def test_a_recording_deleted_before_the_copy_is_said_to_be_unreadable(unprobed_recording: Path) -> None:
    def fail_if_called(*_arguments: object, **_options: object) -> NoReturn:
        raise AssertionError("ffmpeg must not run without the recording")

    unprobed_recording.unlink()
    with pytest.raises(ListeningCopyError, match="^the recording could not be read: No such file or directory$"):
        write_listening_copy(unprobed_recording, run=fail_if_called, free_space_gb=lambda _folder: 100)
    assert list(unprobed_recording.parent.iterdir()) == []


def test_a_part_file_that_cannot_be_created_is_said_to_be(unprobed_recording: Path) -> None:
    def fail_if_called(*_arguments: object, **_options: object) -> NoReturn:
        raise AssertionError("ffmpeg must not run without a file to write")

    copy = listening_copy_of(unprobed_recording)
    copy.with_name(f".{copy.name}.part").mkdir()  # nothing can be created where a folder is
    with pytest.raises(ListeningCopyError, match="^the listening copy could not be created: Is a directory$"):
        write_listening_copy(unprobed_recording, run=fail_if_called, free_space_gb=lambda _folder: 100)


def test_an_os_error_without_a_reason_is_named_as_unknown(unprobed_recording: Path) -> None:
    def fail_without_a_reason(*_arguments: object, **_options: object) -> NoReturn:
        raise OSError("no errno, so no strerror")

    with pytest.raises(ListeningCopyError) as free_space_raised:
        write_listening_copy(unprobed_recording, free_space_gb=fail_without_a_reason)
    with pytest.raises(ListeningCopyError) as run_raised:
        write_listening_copy(unprobed_recording, run=fail_without_a_reason, free_space_gb=lambda _folder: 100)
    assert str(free_space_raised.value) == "the free space could not be checked: unknown error"
    assert str(run_raised.value) == "ffmpeg could not be run: unknown error"


def failure_message_for_stderr(recording: Path, stderr: str) -> str:
    """Return the error a failed ffmpeg run with this stderr gives."""

    def failing_run(command: list[str], **_options: object) -> NoReturn:
        raise subprocess.CalledProcessError(1, command, stderr=stderr)

    with pytest.raises(ListeningCopyError) as raised:
        write_listening_copy(recording, run=failing_run, free_space_gb=lambda _folder: 100)
    return str(raised.value)


def test_an_ffmpeg_without_libopus_is_named_in_the_message(unprobed_recording: Path) -> None:
    # ffmpeg's first line names the cause, and its last what failed in the end; the lines between add nothing.
    message = failure_message_for_stderr(unprobed_recording, NO_LIBOPUS_STDERR)
    expected = (
        "ffmpeg could not mix the recording: Unknown encoder 'libopus'; Error opening output files: Encoder not found"
    )
    assert message == expected


def test_a_single_ffmpeg_error_line_is_given_once(unprobed_recording: Path) -> None:
    message = failure_message_for_stderr(unprobed_recording, "[out#0/ogg @ 0x5f1e2d3c4b5a] Conversion failed!\n")
    assert message == "ffmpeg could not mix the recording: Conversion failed!"


def test_a_long_ffmpeg_error_is_cut_short(unprobed_recording: Path) -> None:
    message = failure_message_for_stderr(unprobed_recording, f"{'x' * 1000}\n{'y' * 1000}\n")
    stderr_summary = message.removeprefix("ffmpeg could not mix the recording: ")
    assert len(stderr_summary) == MAX_STDERR_SUMMARY_CHARS
    assert stderr_summary.endswith("…")
