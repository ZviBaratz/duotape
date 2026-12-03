"""The transcription job file: the recording's path and language, handed to the transcription unit privately."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import UnitError
from duotape.transcription_job import (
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
    launch_transcription_unit(RECORDING, "de", paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit)
    ((unit, command, options),) = start_unit.started
    assert unit.startswith(TRANSCRIBE_UNIT_PREFIX)
    assert not any("board" in argument for argument in command)
    job_file = Path(command[command.index("--job") + 1])
    assert command[:2] == [str(LAUNCHER), "transcribe"]
    assert "--wait-for-call-end" in command and "--notify" in command
    assert json.loads(job_file.read_text(encoding="utf-8")) == {"recording": str(RECORDING), "language": "de"}
    assert options["properties"] == ["Nice=10"]


def test_a_refused_transcription_unit_leaves_no_job_file(paths: RuntimePaths) -> None:
    start_unit = FakeUnitStarter(refusal=UnitError("could not start duotape-transcribe-1: refused"))
    with pytest.raises(UnitError):
        launch_transcription_unit(
            RECORDING, "de", paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit
        )
    assert list(paths.root.iterdir()) == []
