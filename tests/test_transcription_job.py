"""The transcription job file: the recording's path and language, handed to the transcription unit privately."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
from pathlib import Path

import pytest

from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import UnitError
from duotape.transcription_job import (
    JOB_FILE_PREFIX,
    TRANSCRIBE_UNIT_PREFIX,
    TranscriptionJob,
    TranscriptionJobError,
    launch_transcription_unit,
    take_transcription_job,
    write_transcription_job,
)

LAUNCHER = Path("/opt/duotape/bin/duotape")
RECORDING = Path("/home/user/Documents/Recordings/2026-11-26_1000_board-call/2026-11-26_1000_board-call.mka")


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    runtime_paths = RuntimePaths(tmp_path / "runtime")
    runtime_paths.root.mkdir(mode=0o700)
    return runtime_paths


def test_a_job_file_is_owner_only_and_read_once(paths: RuntimePaths) -> None:
    job_file = write_transcription_job(paths, TranscriptionJob(RECORDING, "de"))
    assert job_file.parent == paths.root
    assert stat.S_IMODE(job_file.stat().st_mode) == 0o600
    assert take_transcription_job(job_file) == TranscriptionJob(RECORDING, "de")
    assert not job_file.exists()


def test_every_job_gets_a_file_of_its_own(paths: RuntimePaths) -> None:
    first_job_file = write_transcription_job(paths, TranscriptionJob(RECORDING, "en"))
    second_job_file = write_transcription_job(paths, TranscriptionJob(RECORDING, "de"))
    assert first_job_file != second_job_file


@pytest.mark.parametrize("job_text", [None, "not json", '{"recording": "/r.mka"}', '{"language": "en"}', "[]"])
def test_a_missing_or_broken_job_is_an_error(paths: RuntimePaths, job_text: str | None) -> None:
    job_file = paths.root / "transcription-job-broken.json"
    if job_text is not None:
        job_file.write_text(job_text, encoding="utf-8")
    with pytest.raises(TranscriptionJobError):
        take_transcription_job(job_file)
    assert not job_file.exists()


class FakeUnitStarter:
    def __init__(self, *, refusal: UnitError | None = None) -> None:
        self.started: list[tuple[str, list[str], dict[str, object]]] = []
        self.refusal = refusal

    def __call__(self, unit: str, command: list[str], **options: object) -> None:
        if self.refusal is not None:
            raise self.refusal
        self.started.append((unit, list(command), options))


def test_the_transcription_units_arguments_hold_only_the_job_file(paths: RuntimePaths) -> None:
    # It waits up to two hours for the call to end; a path in its arguments named the meeting that whole time.
    start_unit = FakeUnitStarter()
    is_started = launch_transcription_unit(
        RECORDING, "de", paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit
    )
    assert is_started is True
    ((unit, command, options),) = start_unit.started
    assert unit.startswith(TRANSCRIBE_UNIT_PREFIX)
    assert not any("board" in argument for argument in command)
    job_file = Path(command[command.index("--job") + 1])
    assert command[:2] == [str(LAUNCHER), "transcribe"]
    assert "--wait-for-call-end" in command and "--notify" in command
    assert json.loads(job_file.read_text(encoding="utf-8")) == {"recording": str(RECORDING), "language": "de"}
    assert options["properties"] == ["Nice=10"]


class FakeLoadedUnits:
    """Answers whether systemd holds a unit, noting each unit asked about."""

    def __init__(self, loaded_units: set[str]) -> None:
        self.loaded_units = loaded_units
        self.asked: list[str] = []

    def __call__(self, unit: str) -> bool:
        self.asked.append(unit)
        return unit in self.loaded_units


NO_UNIT_LOADED = FakeLoadedUnits(set())


def test_a_refused_transcription_unit_leaves_no_job_file(paths: RuntimePaths) -> None:
    start_unit = FakeUnitStarter(refusal=UnitError("could not start duotape-transcribe-1: refused"))
    with pytest.raises(UnitError):
        launch_transcription_unit(
            RECORDING,
            "de",
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=start_unit,
            is_unit_loaded=NO_UNIT_LOADED,
        )
    assert list(paths.root.iterdir()) == []


@pytest.mark.parametrize(
    "failure_to_start",
    [FileNotFoundError("systemd-run"), PermissionError("systemd-run"), KeyboardInterrupt()],
    ids=["command-cannot-run", "permission-denied", "interrupt"],
)
def test_a_unit_that_fails_to_start_in_any_way_leaves_no_job_file(
    paths: RuntimePaths, failure_to_start: BaseException
) -> None:
    def fail_to_start(_unit: str, _command: list[str], **_options: object) -> None:
        raise failure_to_start

    with pytest.raises(type(failure_to_start)) as raised:
        launch_transcription_unit(
            RECORDING,
            "de",
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=fail_to_start,
            is_unit_loaded=NO_UNIT_LOADED,
        )
    assert raised.value is failure_to_start
    assert list(paths.root.iterdir()) == []


def test_an_interrupt_while_the_unit_is_named_leaves_no_job_file(paths: RuntimePaths) -> None:
    # RECORDING's folder does not exist, so the unit is named after the time, which is where the interrupt comes.
    interrupt = KeyboardInterrupt()

    def interrupt_the_clock() -> float:
        raise interrupt

    with pytest.raises(KeyboardInterrupt) as raised:
        launch_transcription_unit(
            RECORDING,
            "de",
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=FakeUnitStarter(),
            is_unit_loaded=NO_UNIT_LOADED,
            wall_clock=interrupt_the_clock,
        )
    assert raised.value is interrupt
    assert list(paths.root.iterdir()) == []


@pytest.fixture
def job_files_cannot_be_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse_to_delete(path: Path, missing_ok: bool = False) -> None:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))

    monkeypatch.setattr(Path, "unlink", refuse_to_delete)


def assert_the_deletion_was_warned_of_without_the_meeting(caplog: pytest.LogCaptureFixture) -> None:
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any(JOB_FILE_PREFIX in warning for warning in warnings)
    for warning in warnings:
        assert str(RECORDING.parent) not in warning


@pytest.mark.usefixtures("job_files_cannot_be_deleted")
@pytest.mark.parametrize(
    "failure_to_start",
    [
        UnitError("could not start duotape-transcribe-1: refused"),
        PermissionError(errno.EACCES, "Permission denied", "systemd-run"),
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
        KeyboardInterrupt(),
    ],
    ids=["refused", "not-executable", "fork-fails", "interrupt"],
)
def test_a_job_file_that_cannot_be_deleted_does_not_hide_why_the_unit_did_not_start(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, failure_to_start: BaseException
) -> None:
    def fail_to_start(_unit: str, _command: list[str], **_options: object) -> None:
        raise failure_to_start

    with pytest.raises(type(failure_to_start)) as raised:
        launch_transcription_unit(
            RECORDING,
            "de",
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=fail_to_start,
            is_unit_loaded=NO_UNIT_LOADED,
        )
    assert raised.value is failure_to_start
    assert_the_deletion_was_warned_of_without_the_meeting(caplog)


@pytest.mark.usefixtures("job_files_cannot_be_deleted")
def test_a_job_file_that_cannot_be_deleted_after_a_refusal_while_the_transcription_runs_starts_nothing(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    def every_unit_is_loaded(_unit: str) -> bool:
        return True

    start_unit = FakeUnitStarter(refusal=UnitError("could not start duotape-transcribe-1: Unit already exists"))
    is_started = launch_transcription_unit(
        RECORDING,
        "de",
        paths=paths,
        launcher=LAUNCHER,
        environment={},
        start_unit=start_unit,
        is_unit_loaded=every_unit_is_loaded,
    )
    assert is_started is False
    assert_the_deletion_was_warned_of_without_the_meeting(caplog)


def make_recording(parent: Path, folder_name: str = "2026-11-26_1000_board-call") -> Path:
    folder = parent / folder_name
    folder.mkdir(mode=0o700)
    recording = folder / f"{folder_name}.mka"
    recording.write_bytes(b"flac")
    return recording


def launched_unit(recording: Path, paths: RuntimePaths, *, now_s: float) -> str:
    start_unit = FakeUnitStarter()
    launch_transcription_unit(
        recording,
        "en",
        paths=paths,
        launcher=LAUNCHER,
        environment={},
        start_unit=start_unit,
        is_unit_loaded=NO_UNIT_LOADED,
        wall_clock=lambda: now_s,
    )
    ((unit, _command, _options),) = start_unit.started
    return unit


def test_the_transcription_unit_is_named_after_its_meeting_folder(tmp_path: Path, paths: RuntimePaths) -> None:
    # One name for one folder, whenever it is launched, so systemd never runs two transcriptions of one recording.
    recording = make_recording(tmp_path)
    another_recording = make_recording(tmp_path, "2026-11-26_1100_board-call")
    first_unit = launched_unit(recording, paths, now_s=1000.0)
    assert first_unit.startswith(TRANSCRIBE_UNIT_PREFIX)
    assert launched_unit(recording, paths, now_s=2000.0) == first_unit
    assert launched_unit(another_recording, paths, now_s=1000.0) != first_unit


def test_a_refusal_while_the_folders_transcription_runs_starts_nothing_and_says_nothing(
    tmp_path: Path, paths: RuntimePaths
) -> None:
    recording = make_recording(tmp_path)
    running_unit = launched_unit(recording, paths, now_s=1000.0)
    for job_file in paths.root.iterdir():
        job_file.unlink()
    start_unit = FakeUnitStarter(refusal=UnitError(f"could not start {running_unit}: Unit already exists"))
    is_unit_loaded = FakeLoadedUnits({running_unit})
    is_started = launch_transcription_unit(
        recording,
        "en",
        paths=paths,
        launcher=LAUNCHER,
        environment={},
        start_unit=start_unit,
        is_unit_loaded=is_unit_loaded,
    )
    assert is_started is False
    assert is_unit_loaded.asked == [running_unit]
    assert list(paths.root.iterdir()) == []


def test_a_refusal_while_the_unit_is_not_loaded_is_raised(tmp_path: Path, paths: RuntimePaths) -> None:
    recording = make_recording(tmp_path)
    start_unit = FakeUnitStarter(refusal=UnitError("could not start the unit: Transaction is destructive"))
    is_unit_loaded = FakeLoadedUnits(set())
    with pytest.raises(UnitError, match="Transaction is destructive"):
        launch_transcription_unit(
            recording,
            "en",
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=start_unit,
            is_unit_loaded=is_unit_loaded,
        )
    assert len(is_unit_loaded.asked) == 1
    assert list(paths.root.iterdir()) == []


def test_a_refusal_whose_unit_cannot_be_looked_up_is_raised(tmp_path: Path, paths: RuntimePaths) -> None:
    recording = make_recording(tmp_path)
    start_unit = FakeUnitStarter(refusal=UnitError("could not start the unit: refused"))

    def fail_to_answer(_unit: str) -> bool:
        raise UnitError("systemctl did not answer within 15 s")

    with pytest.raises(UnitError, match="refused"):
        launch_transcription_unit(
            recording,
            "en",
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=start_unit,
            is_unit_loaded=fail_to_answer,
        )
    assert list(paths.root.iterdir()) == []
