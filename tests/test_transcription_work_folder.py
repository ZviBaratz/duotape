"""The transcription's work folder: a killed run's is removed by the next run, a live run's never is."""

from __future__ import annotations

import errno
import fcntl
import logging
import os
import shutil
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from conftest import run_as_another_user
from duotape import transcription
from duotape.config import Settings
from duotape.transcription import (
    SpeakerTrack,
    StreamInfo,
    TranscriptionError,
    default_transcript_path,
    transcribe_recording,
)
from duotape.transcription_work_folder import WORK_FOLDER_ATTEMPTS
from whisper_fakes import write_silent_wav

MEETING_NAME = "2026-12-05_1000_weekly-sync"
WORK_FOLDER_PREFIX = ".transcribe-"
# tempfile.mkdtemp names a work folder with the prefix and 8 characters of "a" to "z", "0" to "9" and "_".
LEFTOVER_NAME = f"{WORK_FOLDER_PREFIX}killed_1"
WORK_FOLDER_LOGGER = "duotape.transcription_work_folder"
DIRECTORY_LOCK_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# Each side's audio, as the fake ffmpeg writes it: its length only sets whisper.cpp's time limit.
WAV_DURATION_S = 1.0


def make_recording(tmp_path: Path) -> Path:
    """Create ``<recordings>/<meeting>/<meeting>.mka`` and return the recording's path."""
    meeting_folder = tmp_path / "recordings" / MEETING_NAME
    meeting_folder.mkdir(parents=True)
    recording = meeting_folder / f"{MEETING_NAME}.mka"
    recording.write_bytes(b"flac")
    return recording


def fake_the_transcription_steps(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[Path]:
    """Replace ffprobe, ffmpeg and whisper with fakes that write their files; return the work folders they wrote in."""
    used_work_folders: list[Path] = []
    two_streams = [StreamInfo(1, "Them"), StreamInfo(1, "Me")]

    def write_the_wav(_recording: Path, _track: object, wav_path: Path) -> None:
        used_work_folders.append(wav_path.parent)
        write_silent_wav(wav_path, WAV_DURATION_S)  # fails, as ffmpeg would, when the work folder is gone

    def write_the_json(
        _transcriber: object, _model: Path, _wav: Path, _language: str, output_base: Path, **_options: object
    ) -> Path:
        json_path = output_base.with_suffix(".json")
        json_path.write_text('{"transcription": []}', encoding="utf-8")
        return json_path

    monkeypatch.setattr(transcription, "check_prerequisites", lambda *_arguments: tmp_path / "model.bin")
    monkeypatch.setattr(transcription, "read_stream_layout", lambda _recording: two_streams)
    monkeypatch.setattr(transcription, "extract_speaker_audio", write_the_wav)
    monkeypatch.setattr(transcription, "run_whisper", write_the_json)
    return used_work_folders


def make_leftover(meeting_folder: Path, name: str = LEFTOVER_NAME) -> Path:
    """Create a work folder as a killed run leaves it: a WAV of the meeting's audio inside."""
    leftover = meeting_folder / name
    leftover.mkdir(mode=0o700)
    (leftover / "track0.wav").write_bytes(b"RIFF meeting audio")
    return leftover


def make_folder_elsewhere(tmp_path: Path) -> Path:
    """Create a folder outside the meeting folder, with a file in it, that nothing may touch."""
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "keep.txt").write_text("keep", encoding="utf-8")
    return elsewhere


@contextmanager
def lock_held_on(folder: Path) -> Iterator[None]:
    """Hold an exclusive flock on a folder for the block, as a live transcription holds its work folder's."""
    descriptor = os.open(folder, DIRECTORY_LOCK_FLAGS)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(descriptor)


def work_folders_in(folder: Path) -> list[Path]:
    """Return the entries of a folder whose names are those of transcription work folders."""
    return [entry for entry in folder.iterdir() if entry.name.startswith(WORK_FOLDER_PREFIX)]


def test_a_killed_runs_work_folder_is_removed_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    leftover = make_leftover(recording.parent)
    elsewhere = make_folder_elsewhere(tmp_path)
    # A link inside the leftover is removed as a link: what it points at stays.
    (leftover / "link-elsewhere").symlink_to(elsewhere, target_is_directory=True)
    caplog.set_level(logging.INFO, logger=WORK_FOLDER_LOGGER)

    transcribe_recording(recording, "en", Settings())

    assert not leftover.exists()
    assert (elsewhere / "keep.txt").read_text(encoding="utf-8") == "keep"
    assert default_transcript_path(recording).exists()
    assert "1 work folder" in caplog.text
    assert MEETING_NAME not in caplog.text


def test_the_work_folder_of_a_live_run_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    live_work_folder = make_leftover(recording.parent, f"{WORK_FOLDER_PREFIX}live_run")

    with lock_held_on(live_work_folder):
        transcribe_recording(recording, "en", Settings())

    assert (live_work_folder / "track0.wav").exists()


def test_a_link_named_like_a_work_folder_is_neither_followed_nor_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    elsewhere = make_folder_elsewhere(tmp_path)
    link = recording.parent / f"{WORK_FOLDER_PREFIX}symlink1"
    link.symlink_to(elsewhere, target_is_directory=True)

    transcribe_recording(recording, "en", Settings())

    assert link.is_symlink()
    assert (elsewhere / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_a_file_named_like_a_work_folder_is_left_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    file_named_like_a_work_folder = recording.parent / f"{WORK_FOLDER_PREFIX}file1234"
    file_named_like_a_work_folder.write_text("mine", encoding="utf-8")

    transcribe_recording(recording, "en", Settings())

    assert file_named_like_a_work_folder.read_text(encoding="utf-8") == "mine"


@pytest.mark.parametrize("suffix", ["notes", "models", "NOTES123", "abcdefghi", "abc-1234"])
def test_a_folder_named_unlike_what_tempfile_makes_is_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, suffix: str
) -> None:
    # `duotape transcribe ~/call.wav` looks in the home folder, where ".transcribe-models" may be anything.
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    folder_of_the_users_own = make_leftover(recording.parent, f"{WORK_FOLDER_PREFIX}{suffix}")

    transcribe_recording(recording, "en", Settings())

    assert (folder_of_the_users_own / "track0.wav").exists()


def test_the_work_folder_a_killed_run_made_is_removed_by_the_next_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)
    real_rmtree = shutil.rmtree
    with monkeypatch.context() as killed_before_its_cleanup:
        killed_before_its_cleanup.setattr(shutil, "rmtree", lambda *_arguments, **_options: None)
        transcribe_recording(recording, "en", Settings())
    assert shutil.rmtree is real_rmtree
    killed_runs_work_folder = used_work_folders[0]
    assert (killed_runs_work_folder / "track0.wav").exists()

    transcribe_recording(recording, "en", Settings())

    assert work_folders_in(recording.parent) == []


def test_another_users_folder_named_like_a_work_folder_is_kept(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    leftover = make_leftover(recording.parent)
    run_as_another_user(monkeypatch)

    transcribe_recording(recording, "en", Settings())

    assert (leftover / "track0.wav").exists()


def test_work_folders_outside_the_meeting_folder_are_not_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    recordings_folder = recording.parent.parent
    other_meeting_folder = recordings_folder / "2026-12-04_0900_standup"
    other_meeting_folder.mkdir()
    leftovers_elsewhere = [make_leftover(recordings_folder), make_leftover(other_meeting_folder)]

    transcribe_recording(recording, "en", Settings())

    assert all((leftover / "track0.wav").exists() for leftover in leftovers_elsewhere)


def test_a_leftover_that_cannot_be_removed_costs_the_transcription_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    leftover = make_leftover(recording.parent)
    real_rmtree = shutil.rmtree

    def rmtree_refusing_the_leftover(path: str | os.PathLike[str], *arguments: Any, **options: Any) -> None:
        if Path(path).name == LEFTOVER_NAME:
            # The error's own text names the meeting folder, as a real one would.
            raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(leftover))
        real_rmtree(path, *arguments, **options)

    monkeypatch.setattr(shutil, "rmtree", rmtree_refusing_the_leftover)
    caplog.set_level(logging.INFO, logger=WORK_FOLDER_LOGGER)

    transcript_path = transcribe_recording(recording, "en", Settings())

    assert transcript_path.exists()
    assert leftover.exists()
    warnings = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert [record.getMessage().endswith(os.strerror(errno.EACCES)) for record in warnings] == [True]
    assert MEETING_NAME not in caplog.text


def test_an_unexpected_error_while_looking_for_leftovers_costs_the_transcription_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    make_leftover(recording.parent)
    real_rmtree = shutil.rmtree

    def rmtree_with_a_bug(path: str | os.PathLike[str], *arguments: Any, **options: Any) -> None:
        if Path(path).name == LEFTOVER_NAME:
            raise RuntimeError("a bug")
        real_rmtree(path, *arguments, **options)

    monkeypatch.setattr(shutil, "rmtree", rmtree_with_a_bug)
    caplog.set_level(logging.INFO, logger=WORK_FOLDER_LOGGER)

    transcript_path = transcribe_recording(recording, "en", Settings())

    assert transcript_path.exists()
    assert [record.levelno for record in caplog.records] == [logging.ERROR]


def test_where_folders_cannot_be_locked_every_work_folder_is_kept_and_the_transcript_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Should a filesystem refuse every lock (an error other than "held"), nothing is taken for a leftover.
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    leftover = make_leftover(recording.parent)

    def refuse_every_lock(_descriptor: int, _operation: int) -> None:
        raise OSError(errno.EBADF, os.strerror(errno.EBADF))

    monkeypatch.setattr(fcntl, "flock", refuse_every_lock)
    caplog.set_level(logging.INFO, logger=WORK_FOLDER_LOGGER)

    transcript_path = transcribe_recording(recording, "en", Settings())

    assert transcript_path.exists()
    assert (leftover / "track0.wav").exists()
    assert work_folders_in(recording.parent) == [leftover]
    assert MEETING_NAME not in caplog.text


def test_the_runs_own_work_folder_is_locked_while_it_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)
    write_the_wav = transcription.extract_speaker_audio
    lock_attempts: list[str] = []

    def try_to_take_the_lock_then_write_the_wav(recording: Path, track: SpeakerTrack, wav_path: Path) -> None:
        descriptor = os.open(wav_path.parent, DIRECTORY_LOCK_FLAGS)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            lock_attempts.append("taken")
        except BlockingIOError:
            lock_attempts.append("held by the run")
        finally:
            os.close(descriptor)
        write_the_wav(recording, track, wav_path)

    monkeypatch.setattr(transcription, "extract_speaker_audio", try_to_take_the_lock_then_write_the_wav)

    transcribe_recording(recording, "en", Settings())

    assert lock_attempts == ["held by the run", "held by the run"]
    assert len(set(used_work_folders)) == 1


def test_the_runs_own_work_folder_is_removed_when_it_ends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)

    transcribe_recording(recording, "en", Settings())

    assert used_work_folders
    assert work_folders_in(recording.parent) == []


def test_the_runs_own_work_folder_is_removed_when_it_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)

    def fail_like_whisper(*_arguments: object, **_options: object) -> Path:
        raise TranscriptionError("whisper.cpp failed (exit 1): out of memory")

    monkeypatch.setattr(transcription, "run_whisper", fail_like_whisper)

    with pytest.raises(TranscriptionError, match="out of memory"):
        transcribe_recording(recording, "en", Settings())

    assert used_work_folders
    assert work_folders_in(recording.parent) == []


def test_a_work_folder_gone_before_the_run_ends_leaves_the_runs_own_error_to_say_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The meeting folder was deleted during the transcription.
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)

    def lose_the_work_folder_and_fail(
        _transcriber: object, _model: Path, wav_path: Path, *_arguments: object, **_options: object
    ) -> Path:
        shutil.rmtree(wav_path.parent)
        raise TranscriptionError("whisper.cpp failed (exit 2): cannot open track0.wav")

    monkeypatch.setattr(transcription, "run_whisper", lose_the_work_folder_and_fail)

    with pytest.raises(TranscriptionError, match="cannot open track0.wav"):
        transcribe_recording(recording, "en", Settings())


def test_a_meeting_folder_moved_during_the_run_has_its_work_folder_removed_where_it_is_now(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    moved_meeting_folder = recording.parent.with_name("2026-12-05_1000_renamed-by-hand")
    write_the_json = transcription.run_whisper

    def write_the_json_then_move_the_meeting_folder(*arguments: Any, **options: Any) -> Path:
        json_path = write_the_json(*arguments, **options)
        recording.parent.rename(moved_meeting_folder)
        return json_path

    monkeypatch.setattr(transcription, "run_whisper", write_the_json_then_move_the_meeting_folder)

    with pytest.raises(TranscriptionError, match="could not be read"):
        transcribe_recording(recording, "en", Settings())

    assert work_folders_in(moved_meeting_folder) == []


def test_a_new_work_folder_that_another_run_removed_before_its_lock_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)
    real_mkdtemp = tempfile.mkdtemp
    removed_folders: list[Path] = []

    def mkdtemp_whose_first_folder_another_run_removes(*arguments: Any, **options: Any) -> str:
        new_folder = real_mkdtemp(*arguments, **options)
        if not removed_folders:
            # Another run looked for leftovers between this folder's making and its lock, and took it for one.
            os.rmdir(new_folder)
            removed_folders.append(Path(new_folder))
        return new_folder

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp_whose_first_folder_another_run_removes)

    transcript_path = transcribe_recording(recording, "en", Settings())

    assert transcript_path.exists()
    assert removed_folders and removed_folders[0] not in used_work_folders
    assert work_folders_in(recording.parent) == []


def test_a_new_work_folder_that_another_run_locked_first_is_left_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)
    real_mkdtemp = tempfile.mkdtemp
    folders_locked_by_another_run: list[tuple[Path, int]] = []

    def mkdtemp_whose_first_folder_another_run_locks(*arguments: Any, **options: Any) -> str:
        new_folder = real_mkdtemp(*arguments, **options)
        if not folders_locked_by_another_run:
            # Another run took this folder for a leftover and locked it, to remove it.
            descriptor = os.open(new_folder, DIRECTORY_LOCK_FLAGS)
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            folders_locked_by_another_run.append((Path(new_folder), descriptor))
        return new_folder

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp_whose_first_folder_another_run_locks)

    try:
        transcript_path = transcribe_recording(recording, "en", Settings())
    finally:
        for _folder, descriptor in folders_locked_by_another_run:
            os.close(descriptor)

    assert transcript_path.exists()
    locked_folder = folders_locked_by_another_run[0][0]
    assert locked_folder not in used_work_folders
    # Removing it is the other run's work, done under its lock.
    assert work_folders_in(recording.parent) == [locked_folder]


def path_of_descriptor(descriptor: int) -> Path:
    """Return the path a descriptor was opened with, as the kernel tells it."""
    return Path(os.readlink(f"/proc/self/fd/{descriptor}"))


def test_a_new_work_folder_that_another_run_removed_before_its_lock_was_taken_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Another run locked the new folder, removed it and let its lock go, after this run opened it: the lock this run
    # then takes is on a folder that is gone.
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)
    real_flock = fcntl.flock
    removed_folders: list[Path] = []

    def flock_after_another_run_removed_the_first_folder(descriptor: int, operation: int) -> None:
        if not removed_folders:
            removed_folder = path_of_descriptor(descriptor)
            os.rmdir(removed_folder)
            removed_folders.append(removed_folder)
        real_flock(descriptor, operation)

    monkeypatch.setattr(fcntl, "flock", flock_after_another_run_removed_the_first_folder)

    transcript_path = transcribe_recording(recording, "en", Settings())

    assert transcript_path.exists()
    assert removed_folders and removed_folders[0] not in used_work_folders


def test_a_leftovers_name_that_names_another_folder_once_locked_is_not_removed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    fake_the_transcription_steps(monkeypatch, tmp_path)
    leftover = make_leftover(recording.parent)
    moved_leftover = recording.parent / f"{WORK_FOLDER_PREFIX}moved_00"
    real_flock = fcntl.flock
    folders_put_at_the_name: list[Path] = []

    def flock_then_put_another_folder_at_the_name(descriptor: int, operation: int) -> None:
        real_flock(descriptor, operation)
        if not folders_put_at_the_name:
            # Between the lock and the removal, the leftover is moved away and another folder takes its name.
            leftover.rename(moved_leftover)
            folders_put_at_the_name.append(make_leftover(recording.parent))

    monkeypatch.setattr(fcntl, "flock", flock_then_put_another_folder_at_the_name)

    transcribe_recording(recording, "en", Settings())

    assert (leftover / "track0.wav").exists()


def test_a_run_whose_every_new_work_folder_is_taken_gives_up_after_a_few_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_recording(tmp_path)
    used_work_folders = fake_the_transcription_steps(monkeypatch, tmp_path)
    real_mkdtemp = tempfile.mkdtemp
    removed_folders: list[Path] = []

    def mkdtemp_whose_folders_another_run_removes(*arguments: Any, **options: Any) -> str:
        new_folder = real_mkdtemp(*arguments, **options)
        os.rmdir(new_folder)
        removed_folders.append(Path(new_folder))
        return new_folder

    monkeypatch.setattr(tempfile, "mkdtemp", mkdtemp_whose_folders_another_run_removes)

    with pytest.raises(OSError, match="work folder"):
        transcribe_recording(recording, "en", Settings())

    assert len(removed_folders) == WORK_FOLDER_ATTEMPTS
    assert used_work_folders == []
