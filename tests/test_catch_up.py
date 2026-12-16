"""The catch-up of missed work: the transcripts and listening copies a logout, a power-off or a crash cut short."""

from __future__ import annotations

import dataclasses
import fcntl
import json
import logging
import os
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from duotape.catch_up import (
    SAVE_END_POLL_INTERVAL_S,
    SAVE_END_WAIT_LIMIT_S,
    CatchUpDependencies,
    DropMark,
    LaunchListeningCopy,
    LaunchTranscript,
    LeaveMark,
    decide_due_work,
    production_catch_up_dependencies,
    run_catch_up,
)
from duotape.catch_up_unit import (
    CATCH_UP_COMMAND,
    CATCH_UP_DESCRIPTION,
    build_catch_up_run_command,
    catch_up_command,
    start_catch_up_unit,
)
from duotape.config import ConfigError, Settings
from duotape.due_work import (
    DUE_MARK_VERSION,
    MAX_JOB_ATTEMPTS,
    DueKind,
    DueMark,
    InvalidMark,
    UnknownVersion,
    due_mark_path,
    read_due_mark,
    write_due_mark,
)
from duotape.listening_copy_job import ListeningCopyJob
from duotape.recent_recordings import list_meeting_folders
from duotape.recording_folder import LISTENING_COPY_SUFFIX, recording_file
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import (
    BACKGROUND_JOB_NICENESS,
    CATCH_UP_RUNTIME_LIMIT_S,
    CATCH_UP_UNIT,
    LISTENING_COPY_UNIT_PREFIX,
    TRANSCRIBE_UNIT_PREFIX,
    UnitError,
    job_unit_name,
)
from duotape.transcript_text import TRANSCRIPT_SUFFIX
from fakes import FAKE_LAUNCHER as LAUNCHER
from fakes import FakeUnitStarter

BOARD_CALL = "2026-12-05_0936_board-call"
# What the journal calls that folder: its start timestamp, never its title.
BOARD_CALL_LABEL = "2026-12-05_0936"
WEEKLY_SYNC = "2026-12-04_1400_weekly-sync"
STANDUP = "2026-12-03_0900_standup"
AUDIO_SUFFIX = ".mka"
IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def make_meeting(recordings_dir: Path, name: str, *, suffix: str = AUDIO_SUFFIX) -> Path:
    """Make a meeting folder named ``name`` holding its recording; return the folder."""
    folder = recordings_dir / name
    folder.mkdir(parents=True, mode=0o700)
    recording_file(folder, suffix).write_bytes(b"recording")
    return folder


def mark_due(
    folder: Path, kind: DueKind, *, attempts: int = 0, language: str = "de", suffix: str = AUDIO_SUFFIX
) -> DueMark:
    """Mark a kind of work due in ``folder``, as the supervisor does at a save; return the mark."""
    mark_language = language if kind is DueKind.TRANSCRIPT else None
    mark = DueMark(recording_file(folder, suffix).name, language=mark_language, attempts=attempts)
    write_due_mark(folder, kind, mark)
    return mark


class FakeWorld:
    """What the catch-up sees and does, recorded as events: the units, the settings, the clock."""

    def __init__(self, recordings_dir: Path) -> None:
        self.settings = Settings(recordings_dir=recordings_dir, language="en")
        self.config_error: ConfigError | None = None
        self.events: list[str] = []
        # The session unit's states, one per read; the last one stays.
        self.session_states = ["inactive"]
        self.is_shutting_down = False
        self.running_jobs: set[tuple[DueKind, str]] = set()
        self.is_transcriber_ready = True
        self.launch_failure: Exception | None = None
        self.listening_copy_jobs: list[ListeningCopyJob] = []
        self.monotonic_s = 0.0
        self.leftover_removal_failure: Exception | None = None

    def dependencies(self) -> CatchUpDependencies:
        return CatchUpDependencies(
            load_settings=self.load_settings,
            read_session_state=self.read_session_state,
            is_shutting_down=self.read_is_shutting_down,
            list_meeting_folders=self.list_meeting_folders,
            is_job_running=self.read_is_job_running,
            is_transcriber_ready=lambda _settings, _language: self.is_transcriber_ready,
            launch_transcription=self.launch_transcription,
            launch_listening_copy=self.launch_listening_copy,
            remove_leftover_work_folders=self.remove_leftover_work_folders,
            sleep=self.sleep,
            monotonic_clock=lambda: self.monotonic_s,
        )

    def load_settings(self) -> Settings:
        if self.config_error is not None:
            raise self.config_error
        return self.settings

    def read_session_state(self) -> str:
        state = self.session_states.pop(0) if len(self.session_states) > 1 else self.session_states[0]
        self.events.append(f"session:{state}")
        return state

    def read_is_shutting_down(self) -> bool:
        self.events.append("shutting-down?")
        return self.is_shutting_down

    def list_meeting_folders(self, recordings_dir: Path) -> list[Path]:
        self.events.append("list")
        return list_meeting_folders(recordings_dir)

    def read_is_job_running(self, kind: DueKind, folder: Path) -> bool:
        return (kind, folder.name) in self.running_jobs

    def launch_transcription(self, recording: Path, language: str) -> bool:
        if self.launch_failure is not None:
            raise self.launch_failure
        self.events.append(f"transcribe:{recording}:{language}")
        return True

    def launch_listening_copy(self, job: ListeningCopyJob) -> bool:
        if self.launch_failure is not None:
            raise self.launch_failure
        self.listening_copy_jobs.append(job)
        self.events.append(f"listening-copy:{job.recording}")
        return True

    def remove_leftover_work_folders(self, folder: Path) -> None:
        self.events.append(f"leftovers:{folder.name}")
        if self.leftover_removal_failure is not None and folder.name == BOARD_CALL:
            raise self.leftover_removal_failure

    def sleep(self, seconds: float) -> None:
        self.events.append(f"sleep:{seconds:g}")
        self.monotonic_s += seconds

    def launches(self) -> list[str]:
        return [event for event in self.events if event.startswith(("transcribe:", "listening-copy:"))]


@pytest.fixture
def recordings_dir(tmp_path: Path) -> Path:
    folder = tmp_path / "Recordings"
    folder.mkdir(mode=0o700)
    return folder


@pytest.fixture
def world(recordings_dir: Path) -> FakeWorld:
    return FakeWorld(recordings_dir)


# --- what is started -----------------------------------------------------------------------------------------------


def test_a_due_transcript_starts_with_its_language_and_the_recordings_full_path(
    recordings_dir: Path, world: FakeWorld
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark = mark_due(folder, DueKind.TRANSCRIPT, language="de")
    assert run_catch_up(world.dependencies()) == 0
    assert world.launches() == [f"transcribe:{folder / f'{BOARD_CALL}.mka'}:de"]
    # The job counts and removes the mark; the catch-up leaves it as it was.
    assert read_due_mark(folder, DueKind.TRANSCRIPT) == mark


def test_a_due_transcript_of_a_video_starts_on_the_video(recordings_dir: Path, world: FakeWorld) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL, suffix=".mp4")
    mark_due(folder, DueKind.TRANSCRIPT, suffix=".mp4")
    run_catch_up(world.dependencies())
    assert world.launches() == [f"transcribe:{folder / f'{BOARD_CALL}.mp4'}:de"]


def test_a_due_listening_copy_starts_without_a_saved_notice(recordings_dir: Path, world: FakeWorld) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.LISTENING_COPY)
    run_catch_up(world.dependencies())
    assert world.listening_copy_jobs == [ListeningCopyJob(folder / f"{BOARD_CALL}.mka", folder, saved_notice=None)]


def test_a_job_started_again_says_so_in_the_journal(
    recordings_dir: Path, world: FakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT)
    with caplog.at_level(logging.INFO):
        run_catch_up(world.dependencies())
    assert f"started the transcript job of {BOARD_CALL_LABEL} again" in caplog.text


def test_a_folder_with_both_marks_starts_both_jobs(recordings_dir: Path, world: FakeWorld) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT)
    mark_due(folder, DueKind.LISTENING_COPY)
    run_catch_up(world.dependencies())
    recording = folder / f"{BOARD_CALL}.mka"
    assert world.launches() == [f"listening-copy:{recording}", f"transcribe:{recording}:de"]


def test_the_work_is_started_newest_first(recordings_dir: Path, world: FakeWorld) -> None:
    for name in (STANDUP, BOARD_CALL, WEEKLY_SYNC):
        mark_due(make_meeting(recordings_dir, name), DueKind.TRANSCRIPT)
    run_catch_up(world.dependencies())
    assert [Path(event.split(":")[1]).parent.name for event in world.launches()] == [BOARD_CALL, WEEKLY_SYNC, STANDUP]


def test_a_folder_without_marks_starts_nothing(recordings_dir: Path, world: FakeWorld) -> None:
    make_meeting(recordings_dir, BOARD_CALL)
    assert run_catch_up(world.dependencies()) == 0
    assert world.launches() == []


# --- the work folders that killed transcriptions left --------------------------------------------------------------


def leftover_and_launch_events(world: FakeWorld) -> list[str]:
    """Return the removals of leftover work folders and the launches, in order, each launch by its folder's name."""
    return [
        event if event.startswith("leftovers:") else f"launch:{Path(event.split(':')[1]).parent.name}"
        for event in world.events
        if event.startswith(("leftovers:", "transcribe:", "listening-copy:"))
    ]


def test_every_meeting_folder_has_its_leftover_work_folders_removed_before_its_work_starts(
    recordings_dir: Path, world: FakeWorld
) -> None:
    # A recording whose transcription is given up, or never due again, would otherwise keep a killed run's audio.
    mark_due(make_meeting(recordings_dir, BOARD_CALL), DueKind.TRANSCRIPT)
    make_meeting(recordings_dir, WEEKLY_SYNC)
    run_catch_up(world.dependencies())
    assert leftover_and_launch_events(world) == [
        f"leftovers:{BOARD_CALL}",
        f"launch:{BOARD_CALL}",
        f"leftovers:{WEEKLY_SYNC}",
    ]


def test_a_failure_while_removing_leftovers_never_stops_the_catch_up(
    recordings_dir: Path, world: FakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    for name in (BOARD_CALL, WEEKLY_SYNC):
        mark_due(make_meeting(recordings_dir, name), DueKind.TRANSCRIPT)
    world.leftover_removal_failure = RuntimeError("a bug")
    with caplog.at_level(logging.ERROR):
        assert run_catch_up(world.dependencies()) == 0
    assert leftover_and_launch_events(world) == [
        f"leftovers:{BOARD_CALL}",
        f"launch:{BOARD_CALL}",
        f"leftovers:{WEEKLY_SYNC}",
        f"launch:{WEEKLY_SYNC}",
    ]
    assert BOARD_CALL_LABEL in caplog.text and BOARD_CALL not in caplog.text


# --- what is given up ----------------------------------------------------------------------------------------------


def remove_the_recording(folder: Path) -> None:
    recording_file(folder, AUDIO_SUFFIX).unlink()


def put_a_link_in_place_of_the_recording(folder: Path) -> None:
    recording = recording_file(folder, AUDIO_SUFFIX)
    elsewhere = folder.parent / "elsewhere.mka"
    recording.rename(elsewhere)
    recording.symlink_to(elsewhere)


def put_a_folder_in_place_of_the_recording(folder: Path) -> None:
    recording = recording_file(folder, AUDIO_SUFFIX)
    recording.unlink()
    recording.mkdir()


def write_the_output(folder: Path, kind: DueKind) -> None:
    output_suffix = TRANSCRIPT_SUFFIX if kind is DueKind.TRANSCRIPT else LISTENING_COPY_SUFFIX
    recording_file(folder, output_suffix).write_text("made by hand")


@pytest.mark.parametrize("kind", list(DueKind))
@pytest.mark.parametrize(
    "change", [remove_the_recording, put_a_link_in_place_of_the_recording, put_a_folder_in_place_of_the_recording]
)
def test_a_mark_whose_recording_is_gone_or_not_a_regular_file_is_given_up(
    recordings_dir: Path, world: FakeWorld, kind: DueKind, change
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, kind)
    change(folder)
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert read_due_mark(folder, kind) is None


@pytest.mark.parametrize("kind", list(DueKind))
def test_a_mark_whose_output_is_there_already_is_given_up(
    recordings_dir: Path, world: FakeWorld, kind: DueKind
) -> None:
    # Work done by hand in the meantime, or a job cut short after it wrote its output.
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, kind)
    write_the_output(folder, kind)
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert read_due_mark(folder, kind) is None


@pytest.mark.parametrize("kind", list(DueKind))
def test_a_mark_cut_short_as_often_as_allowed_is_given_up_silently(
    recordings_dir: Path, world: FakeWorld, kind: DueKind, caplog: pytest.LogCaptureFixture
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, kind, attempts=MAX_JOB_ATTEMPTS)
    with caplog.at_level(logging.INFO):
        run_catch_up(world.dependencies())
    assert world.launches() == []
    assert read_due_mark(folder, kind) is None
    # A log line only: the catch-up shows nothing.
    assert "2026-12-05_0936" in caplog.text and "board-call" not in caplog.text


@pytest.mark.parametrize("kind", list(DueKind))
def test_a_mark_cut_short_less_often_starts_again(recordings_dir: Path, world: FakeWorld, kind: DueKind) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, kind, attempts=MAX_JOB_ATTEMPTS - 1)
    run_catch_up(world.dependencies())
    assert len(world.launches()) == 1


def test_a_transcript_mark_is_given_up_when_transcription_is_turned_off(recordings_dir: Path, world: FakeWorld) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT)
    mark_due(folder, DueKind.LISTENING_COPY)
    world.settings = dataclasses.replace(world.settings, transcribe_after_stop=False)
    run_catch_up(world.dependencies())
    assert world.launches() == [f"listening-copy:{folder / f'{BOARD_CALL}.mka'}"]
    assert read_due_mark(folder, DueKind.TRANSCRIPT) is None


def test_a_transcript_mark_is_given_up_when_the_transcriber_is_not_ready(
    recordings_dir: Path, world: FakeWorld
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT)
    world.is_transcriber_ready = False
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert read_due_mark(folder, DueKind.TRANSCRIPT) is None


@pytest.mark.parametrize("kind", list(DueKind))
@pytest.mark.parametrize("broken_text", ["not json", "[]", json.dumps({"version": DUE_MARK_VERSION})])
def test_a_broken_mark_is_given_up(recordings_dir: Path, world: FakeWorld, kind: DueKind, broken_text: str) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    due_mark_path(folder, kind).write_text(broken_text)
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert not due_mark_path(folder, kind).exists()


def test_a_mark_that_is_a_link_is_given_up_and_what_it_pointed_at_is_kept(
    recordings_dir: Path, world: FakeWorld
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    elsewhere = recordings_dir.parent / "elsewhere.json"
    elsewhere.write_text(json.dumps({"version": 1, "recording": f"{BOARD_CALL}.mka", "attempts": 0}))
    due_mark_path(folder, DueKind.LISTENING_COPY).symlink_to(elsewhere)
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert not due_mark_path(folder, DueKind.LISTENING_COPY).is_symlink()
    assert elsewhere.exists()


# --- what is left alone --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("kind", list(DueKind))
def test_a_mark_of_a_newer_version_is_left_alone(recordings_dir: Path, world: FakeWorld, kind: DueKind) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    newer_mark_text = json.dumps({"version": DUE_MARK_VERSION + 1, "something": "new"})
    due_mark_path(folder, kind).write_text(newer_mark_text)
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert due_mark_path(folder, kind).read_text() == newer_mark_text


@pytest.mark.parametrize("kind", list(DueKind))
@pytest.mark.parametrize("attempts", [0, MAX_JOB_ATTEMPTS])
def test_a_mark_whose_job_runs_is_left_to_that_job(
    recordings_dir: Path, world: FakeWorld, kind: DueKind, attempts: int
) -> None:
    # Only the running job counts or removes its mark, even on its last allowed run.
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark = mark_due(folder, kind, attempts=attempts)
    world.running_jobs.add((kind, BOARD_CALL))
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert read_due_mark(folder, kind) == mark


@pytest.mark.skipif(IS_ROOT, reason="root reads a file whatever its mode")
def test_a_mark_that_cannot_be_read_is_left_and_the_next_folder_still_starts(
    recordings_dir: Path, world: FakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    unreadable_folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(unreadable_folder, DueKind.TRANSCRIPT)
    due_mark_path(unreadable_folder, DueKind.TRANSCRIPT).chmod(0)
    mark_due(make_meeting(recordings_dir, WEEKLY_SYNC), DueKind.TRANSCRIPT)
    with caplog.at_level(logging.WARNING):
        run_catch_up(world.dependencies())
    assert [Path(event.split(":")[1]).parent.name for event in world.launches()] == [WEEKLY_SYNC]
    assert due_mark_path(unreadable_folder, DueKind.TRANSCRIPT).exists()
    assert "cannot read the transcript mark" in caplog.text


@pytest.mark.parametrize("failure", [UnitError("could not start the unit"), OSError(28, "No space left on device")])
def test_a_launch_that_fails_leaves_the_mark_byte_for_byte(
    recordings_dir: Path, world: FakeWorld, failure: Exception, caplog: pytest.LogCaptureFixture
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT, attempts=1)
    mark_due(folder, DueKind.LISTENING_COPY, attempts=2)
    marks_before = {kind: due_mark_path(folder, kind).read_bytes() for kind in DueKind}
    world.launch_failure = failure
    with caplog.at_level(logging.WARNING):
        assert run_catch_up(world.dependencies()) == 0
    assert {kind: due_mark_path(folder, kind).read_bytes() for kind in DueKind} == marks_before
    assert "did not start" in caplog.text


def test_a_failure_in_one_folder_never_costs_another_folders_work(
    recordings_dir: Path, world: FakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    for name in (BOARD_CALL, WEEKLY_SYNC):
        mark_due(make_meeting(recordings_dir, name), DueKind.TRANSCRIPT)
    dependencies = world.dependencies()

    def fail_for_the_board_call(kind: DueKind, folder: Path) -> bool:
        if folder.name == BOARD_CALL:
            raise RuntimeError("a bug")
        return False

    dependencies.is_job_running = fail_for_the_board_call
    with caplog.at_level(logging.ERROR):
        assert run_catch_up(dependencies) == 0
    assert [Path(event.split(":")[1]).parent.name for event in world.launches()] == [WEEKLY_SYNC]
    assert read_due_mark(recordings_dir / BOARD_CALL, DueKind.TRANSCRIPT) is not None


def test_a_job_whose_state_cannot_be_told_is_left_alone(recordings_dir: Path, world: FakeWorld) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark = mark_due(folder, DueKind.TRANSCRIPT, attempts=MAX_JOB_ATTEMPTS)
    dependencies = world.dependencies()

    def cannot_tell(_kind: DueKind, _folder: Path) -> bool:
        raise UnitError("systemctl did not answer within 15 s")

    dependencies.is_job_running = cannot_tell
    run_catch_up(dependencies)
    assert world.launches() == []
    assert read_due_mark(folder, DueKind.TRANSCRIPT) == mark


def test_folders_the_recent_meetings_ignore_are_ignored(tmp_path: Path, recordings_dir: Path, world: FakeWorld) -> None:
    elsewhere = make_meeting(tmp_path / "elsewhere", BOARD_CALL)
    mark_due(elsewhere, DueKind.TRANSCRIPT)
    (recordings_dir / BOARD_CALL).symlink_to(elsewhere, target_is_directory=True)
    mark_due(make_meeting(recordings_dir, "My notes"), DueKind.TRANSCRIPT)
    non_utf8_folder = Path(os.fsdecode(os.fsencode(recordings_dir) + b"/2026-12-03_0900_r\xe9union"))
    non_utf8_folder.mkdir()
    (non_utf8_folder / "meeting.mka").write_bytes(b"recording")
    write_due_mark(non_utf8_folder, DueKind.TRANSCRIPT, DueMark("meeting.mka", "en", 0))
    run_catch_up(world.dependencies())
    assert world.launches() == []
    assert read_due_mark(elsewhere, DueKind.TRANSCRIPT) is not None
    assert read_due_mark(non_utf8_folder, DueKind.TRANSCRIPT) is not None


# --- when nothing is done ------------------------------------------------------------------------------------------


@pytest.mark.parametrize("session_state", ["activating", "active", "reloading"])
def test_nothing_is_done_while_a_recording_runs(recordings_dir: Path, world: FakeWorld, session_state: str) -> None:
    # The end of that recording's save runs the catch-up again.
    mark_due(make_meeting(recordings_dir, BOARD_CALL), DueKind.TRANSCRIPT)
    world.session_states = [session_state]
    assert run_catch_up(world.dependencies()) == 0
    assert world.events == [f"session:{session_state}"]


def test_nothing_is_done_while_the_system_shuts_down(recordings_dir: Path, world: FakeWorld) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark = mark_due(folder, DueKind.TRANSCRIPT, attempts=MAX_JOB_ATTEMPTS)
    world.is_shutting_down = True
    assert run_catch_up(world.dependencies()) == 0
    assert "list" not in world.events and world.launches() == []
    assert read_due_mark(folder, DueKind.TRANSCRIPT) == mark


def test_nothing_is_done_with_a_config_that_cannot_be_read(world: FakeWorld, caplog) -> None:
    world.config_error = ConfigError("bad config")
    with caplog.at_level(logging.WARNING):
        assert run_catch_up(world.dependencies()) == 0
    assert world.events == []
    assert "bad config" in caplog.text


def test_nothing_is_done_when_the_session_state_cannot_be_told(recordings_dir: Path, world: FakeWorld) -> None:
    mark_due(make_meeting(recordings_dir, BOARD_CALL), DueKind.TRANSCRIPT)
    dependencies = world.dependencies()

    def cannot_tell() -> str:
        raise UnitError("systemctl is not installed")

    dependencies.read_session_state = cannot_tell
    assert run_catch_up(dependencies) == 0
    assert world.launches() == []


def test_a_missing_recordings_folder_is_nothing_to_do(tmp_path: Path, world: FakeWorld) -> None:
    world.settings = dataclasses.replace(world.settings, recordings_dir=tmp_path / "not-made-yet")
    assert run_catch_up(world.dependencies()) == 0
    assert world.launches() == []


def test_a_recordings_folder_that_cannot_be_listed_is_logged(
    tmp_path: Path, world: FakeWorld, caplog: pytest.LogCaptureFixture
) -> None:
    file_in_its_place = tmp_path / "a-file"
    file_in_its_place.write_text("not a folder")
    world.settings = dataclasses.replace(world.settings, recordings_dir=file_in_its_place)
    with caplog.at_level(logging.WARNING):
        assert run_catch_up(world.dependencies()) == 0
    assert "cannot list the recordings folder" in caplog.text
    assert world.launches() == []


# --- a save in progress --------------------------------------------------------------------------------------------


def test_a_save_in_progress_is_waited_for_before_any_mark_is_read(recordings_dir: Path, world: FakeWorld) -> None:
    # The save writes its marks before it starts its own jobs; a catch-up that read them first would start the
    # listening copy without the "Saved" notice that save has just shown.
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT)
    world.session_states = ["deactivating", "deactivating", "inactive"]
    run_catch_up(world.dependencies())
    poll_interval = f"sleep:{SAVE_END_POLL_INTERVAL_S:g}"
    assert world.events[:6] == [
        "session:deactivating",
        poll_interval,
        "session:deactivating",
        poll_interval,
        "session:inactive",
        "shutting-down?",
    ]
    assert world.events[6:] == ["list", f"leftovers:{BOARD_CALL}", f"transcribe:{folder / f'{BOARD_CALL}.mka'}:de"]


def test_a_save_followed_by_a_new_recording_does_nothing(recordings_dir: Path, world: FakeWorld) -> None:
    mark_due(make_meeting(recordings_dir, BOARD_CALL), DueKind.TRANSCRIPT)
    world.session_states = ["deactivating", "activating"]
    run_catch_up(world.dependencies())
    assert "list" not in world.events and world.launches() == []


def test_a_save_that_outlasts_the_wait_leaves_everything_for_the_next_start(
    recordings_dir: Path, world: FakeWorld
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark = mark_due(folder, DueKind.TRANSCRIPT, attempts=MAX_JOB_ATTEMPTS)
    world.session_states = ["deactivating"]
    assert run_catch_up(world.dependencies()) == 0
    assert world.monotonic_s >= SAVE_END_WAIT_LIMIT_S
    assert world.monotonic_s < SAVE_END_WAIT_LIMIT_S + 2 * SAVE_END_POLL_INTERVAL_S
    assert "list" not in world.events
    assert read_due_mark(folder, DueKind.TRANSCRIPT) == mark


def test_the_wait_for_a_save_ends_well_within_the_catch_ups_own_limit() -> None:
    # What is left after the longest wait goes to listing the folders and starting their jobs.
    assert SAVE_END_WAIT_LIMIT_S + SAVE_END_POLL_INTERVAL_S <= CATCH_UP_RUNTIME_LIMIT_S * 2 / 3


# --- the decision, on its own --------------------------------------------------------------------------------------


def decide(kind: DueKind, reading, folder: Path, settings: Settings, *, is_running: bool = False):
    return decide_due_work(
        kind,
        reading,
        folder,
        settings,
        is_job_running=lambda _kind, _folder: is_running,
        is_transcriber_ready=lambda _settings, _language: True,
    )


def test_the_decisions_name_what_to_do(recordings_dir: Path) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    settings = Settings(recordings_dir=recordings_dir)
    recording = folder / f"{BOARD_CALL}.mka"
    transcript_mark = DueMark(recording.name, "de", 0)
    copy_mark = DueMark(recording.name, None, 0)
    assert decide(DueKind.TRANSCRIPT, transcript_mark, folder, settings) == LaunchTranscript(recording, "de")
    assert decide(DueKind.LISTENING_COPY, copy_mark, folder, settings) == LaunchListeningCopy(recording)
    assert isinstance(decide(DueKind.TRANSCRIPT, transcript_mark, folder, settings, is_running=True), LeaveMark)
    assert isinstance(decide(DueKind.TRANSCRIPT, UnknownVersion(2), folder, settings), LeaveMark)
    assert isinstance(decide(DueKind.TRANSCRIPT, InvalidMark("it is not JSON"), folder, settings), DropMark)


def test_a_newer_marks_decision_asks_no_unit(recordings_dir: Path) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)

    def fail_if_asked(_kind: DueKind, _folder: Path) -> bool:
        raise AssertionError("a newer mark is left whatever runs")

    decision = decide_due_work(
        DueKind.TRANSCRIPT,
        UnknownVersion(2),
        folder,
        Settings(recordings_dir=recordings_dir),
        is_job_running=fail_if_asked,
        is_transcriber_ready=lambda _settings, _language: True,
    )
    assert isinstance(decision, LeaveMark)


# --- the catch-up's unit -------------------------------------------------------------------------------------------


def test_the_catch_up_unit_runs_the_hidden_command_at_low_priority_for_a_limited_time() -> None:
    start_unit = FakeUnitStarter()
    start_catch_up_unit(LAUNCHER, {"WAYLAND_DISPLAY": "wayland-0"}, start_unit=start_unit)
    ((unit, command, options),) = start_unit.started
    assert unit == CATCH_UP_UNIT == "duotape-catch-up"
    assert command == [str(LAUNCHER), CATCH_UP_COMMAND] == catch_up_command(LAUNCHER)
    assert options["properties"] == [f"Nice={BACKGROUND_JOB_NICENESS}", f"RuntimeMaxSec={CATCH_UP_RUNTIME_LIMIT_S}"]
    assert options["environment"] == {"WAYLAND_DISPLAY": "wayland-0"}
    assert options["description"] == CATCH_UP_DESCRIPTION


def test_a_catch_up_refused_while_one_runs_starts_nothing_and_says_so_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    start_unit = FakeUnitStarter(refusal=UnitError("Unit duotape-catch-up.service was already loaded"))
    asked: list[str] = []

    def is_loaded(unit: str) -> bool:
        asked.append(unit)
        return True

    with caplog.at_level(logging.INFO):
        start_catch_up_unit(LAUNCHER, {}, start_unit=start_unit, is_unit_loaded=is_loaded)
    assert asked == [CATCH_UP_UNIT]
    assert "already runs" in caplog.text


def test_a_catch_up_refused_for_another_reason_is_raised() -> None:
    start_unit = FakeUnitStarter(refusal=UnitError("duotape needs systemd 254 or later"))
    with pytest.raises(UnitError, match="254"):
        start_catch_up_unit(LAUNCHER, {}, start_unit=start_unit, is_unit_loaded=lambda _unit: False)


def test_the_catch_up_unit_is_started_with_exactly_its_literal_name_argv_and_settings() -> None:
    start_unit = FakeUnitStarter()
    start_catch_up_unit(LAUNCHER, {}, start_unit=start_unit)
    assert start_unit.started == [
        (
            "duotape-catch-up",
            [str(LAUNCHER), "_catch-up"],
            {
                "properties": ["Nice=10", f"RuntimeMaxSec={CATCH_UP_RUNTIME_LIMIT_S}"],
                "environment": {},
                "description": "duotape catch-up",
            },
        )
    ]


def test_a_catch_up_refused_while_one_runs_returns_none_and_journals_exactly_under_the_catch_ups_logger(
    caplog: pytest.LogCaptureFixture,
) -> None:
    start_unit = FakeUnitStarter(refusal=UnitError("Unit duotape-catch-up.service was already loaded"))
    with caplog.at_level(logging.INFO):
        returned = start_catch_up_unit(LAUNCHER, {}, start_unit=start_unit, is_unit_loaded=lambda _unit: True)
    assert returned is None
    assert caplog.record_tuples == [
        ("duotape.catch_up", logging.INFO, "duotape-catch-up already runs; it does the work")
    ]


def test_a_catch_up_refused_while_none_runs_raises_the_refusal_itself_and_journals_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    refusal = UnitError("duotape needs systemd 254 or later")
    with caplog.at_level(logging.INFO), pytest.raises(UnitError) as raised:
        start_catch_up_unit(
            LAUNCHER, {}, start_unit=FakeUnitStarter(refusal=refusal), is_unit_loaded=lambda _unit: False
        )
    assert raised.value is refusal
    assert caplog.record_tuples == []


@pytest.mark.parametrize(
    "failure_to_start",
    [FileNotFoundError("systemd-run"), KeyboardInterrupt()],
    ids=["os-error", "interrupt"],
)
def test_a_catch_up_unit_that_fails_to_start_otherwise_raises_as_is_and_asks_nothing(
    failure_to_start: BaseException,
) -> None:
    def fail_to_start(unit: str, command: Sequence[str], **_options: object) -> None:
        raise failure_to_start

    asked: list[str] = []

    def is_loaded(unit: str) -> bool:
        asked.append(unit)
        return True

    with pytest.raises(type(failure_to_start)) as raised:
        start_catch_up_unit(LAUNCHER, {}, start_unit=fail_to_start, is_unit_loaded=is_loaded)
    assert raised.value is failure_to_start
    assert asked == []


def test_the_catch_up_run_command_starts_its_unit_with_systemd_run() -> None:
    run_command = build_catch_up_run_command(LAUNCHER, {"WAYLAND_DISPLAY": "wayland-0", "HOME": "/home/user"})
    assert run_command[:3] == ["systemd-run", "--user", f"--unit={CATCH_UP_UNIT}"]
    assert run_command[-3:] == ["--", str(LAUNCHER), CATCH_UP_COMMAND]
    assert f"RuntimeMaxSec={CATCH_UP_RUNTIME_LIMIT_S}" in run_command
    assert "--setenv=WAYLAND_DISPLAY=wayland-0" in run_command
    assert not any("/home/user" in argument for argument in run_command)


# --- the production wiring -----------------------------------------------------------------------------------------


def wired_dependencies(
    world: FakeWorld, paths: RuntimePaths, start_unit: Callable[..., None], loaded_units: set[str]
) -> CatchUpDependencies:
    """The production dependencies, with systemd and the managers replaced."""
    dependencies = production_catch_up_dependencies(
        paths,
        LAUNCHER,
        {},
        load_settings=world.load_settings,
        read_session_state=world.read_session_state,
        start_unit=start_unit,
        is_unit_loaded=lambda unit: unit in loaded_units,
    )
    return dataclasses.replace(dependencies, is_shutting_down=world.read_is_shutting_down, sleep=world.sleep)


def test_the_jobs_are_started_in_units_named_after_their_folder(
    recordings_dir: Path, world: FakeWorld, paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT)
    mark_due(folder, DueKind.LISTENING_COPY)
    monkeypatch.setattr("duotape.catch_up.missing_transcriber_files", lambda _transcriber, _language: [])
    start_unit = FakeUnitStarter()
    run_catch_up(wired_dependencies(world, paths, start_unit, loaded_units=set()))
    assert [unit for unit, _command, _options in start_unit.started] == [
        job_unit_name(LISTENING_COPY_UNIT_PREFIX, folder),
        job_unit_name(TRANSCRIBE_UNIT_PREFIX, folder),
    ]


def test_the_catch_up_removes_a_killed_transcriptions_work_folder_and_keeps_a_live_ones(
    recordings_dir: Path, world: FakeWorld, paths: RuntimePaths
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    killed_runs_work_folder = folder / ".transcribe-killed_1"
    live_runs_work_folder = folder / ".transcribe-live_run"
    for work_folder in (killed_runs_work_folder, live_runs_work_folder):
        work_folder.mkdir(mode=0o700)
        (work_folder / "track0.wav").write_bytes(b"RIFF meeting audio")
    live_runs_lock = os.open(live_runs_work_folder, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        fcntl.flock(live_runs_lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run_catch_up(wired_dependencies(world, paths, FakeUnitStarter(), loaded_units=set()))
    finally:
        os.close(live_runs_lock)
    assert not killed_runs_work_folder.exists()
    assert (live_runs_work_folder / "track0.wav").exists()


def test_a_transcript_whose_whisper_model_is_missing_is_given_up(
    recordings_dir: Path, world: FakeWorld, paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark_due(folder, DueKind.TRANSCRIPT, language="de")
    languages_asked: list[str] = []

    def missing_for(_transcriber: object, language: str) -> list[Path]:
        languages_asked.append(language)
        return [Path("/models/ggml-large-v3-turbo.bin")]

    monkeypatch.setattr("duotape.catch_up.missing_transcriber_files", missing_for)
    start_unit = FakeUnitStarter()
    run_catch_up(wired_dependencies(world, paths, start_unit, loaded_units=set()))
    assert languages_asked == ["de"] and start_unit.started == []
    assert read_due_mark(folder, DueKind.TRANSCRIPT) is None


@pytest.mark.parametrize(
    ("kind", "prefix"),
    [(DueKind.TRANSCRIPT, TRANSCRIBE_UNIT_PREFIX), (DueKind.LISTENING_COPY, LISTENING_COPY_UNIT_PREFIX)],
)
def test_a_job_whose_unit_is_loaded_is_left_running(
    recordings_dir: Path,
    world: FakeWorld,
    paths: RuntimePaths,
    monkeypatch: pytest.MonkeyPatch,
    kind: DueKind,
    prefix: str,
) -> None:
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark = mark_due(folder, kind, attempts=MAX_JOB_ATTEMPTS)
    monkeypatch.setattr("duotape.catch_up.missing_transcriber_files", lambda _transcriber, _language: [])
    start_unit = FakeUnitStarter()
    run_catch_up(wired_dependencies(world, paths, start_unit, loaded_units={job_unit_name(prefix, folder)}))
    assert start_unit.started == []
    assert read_due_mark(folder, kind) == mark


def test_a_refused_launch_whose_unit_is_loaded_counts_as_running(
    recordings_dir: Path, world: FakeWorld, paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    # The supervisor's own launch, or a job of the last login, started it between the check and the launch.
    folder = make_meeting(recordings_dir, BOARD_CALL)
    mark = mark_due(folder, DueKind.LISTENING_COPY)
    loaded_units: set[str] = set()

    def refuse_as_another_start_won(unit: str, command: Sequence[str], **_options: object) -> None:
        loaded_units.add(unit)
        raise UnitError(f"Unit {unit}.service was already loaded or has a fragment file.")

    dependencies = wired_dependencies(world, paths, refuse_as_another_start_won, loaded_units)
    with caplog.at_level(logging.INFO):
        assert run_catch_up(dependencies) == 0
    assert loaded_units == {job_unit_name(LISTENING_COPY_UNIT_PREFIX, folder)}
    assert "did not start" not in caplog.text
    # Nothing was started, and the journal does not say otherwise.
    assert "started the listening-copy job" not in caplog.text
    assert f"the listening-copy job of {BOARD_CALL_LABEL} runs already; it was not started again" in caplog.text
    assert read_due_mark(folder, DueKind.LISTENING_COPY) == mark
    assert list(paths.root.iterdir()) == []  # no job file is left behind
