"""The private job file shared by the units: written owner-only, read once, always deleted."""

from __future__ import annotations

import errno
import logging
import os
import stat
from pathlib import Path

import pytest

from duotape.job_files import JobFileError, discard_private_job, take_private_job, write_private_job
from duotape.runtime_paths import RuntimePaths

JOB_PREFIX = "example-job-"
JOB_FIELDS = {"recording": "/home/user/Recordings/board-call.mka", "language": "de"}
REQUIRED_KEYS = ("recording", "language")
# The listing of this process's open file descriptors.
OPEN_DESCRIPTORS_FOLDER = Path("/proc/self/fd")


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    runtime_paths = RuntimePaths(tmp_path / "runtime")
    runtime_paths.root.mkdir(mode=0o700)
    return runtime_paths


def test_a_job_file_is_owner_only_and_read_once(paths: RuntimePaths) -> None:
    job_file = write_private_job(paths, JOB_PREFIX, JOB_FIELDS)
    assert job_file.parent == paths.root
    assert job_file.name.startswith(JOB_PREFIX)
    assert stat.S_IMODE(job_file.stat().st_mode) == 0o600
    assert take_private_job(job_file, REQUIRED_KEYS) == JOB_FIELDS
    assert not job_file.exists()


def test_every_job_gets_a_file_of_its_own(paths: RuntimePaths) -> None:
    first_job_file = write_private_job(paths, JOB_PREFIX, JOB_FIELDS)
    second_job_file = write_private_job(paths, JOB_PREFIX, JOB_FIELDS)
    assert first_job_file != second_job_file


@pytest.mark.parametrize(
    "job_text", [None, "not json", '{"recording": "/r.mka"}', '{"language": "en"}', "[]", "3", "null", '"text"']
)
def test_a_missing_or_broken_job_is_an_error_and_its_file_is_deleted(paths: RuntimePaths, job_text: str | None) -> None:
    job_file = paths.root / "example-job-broken.json"
    if job_text is not None:
        job_file.write_text(job_text, encoding="utf-8")
    with pytest.raises(JobFileError):
        take_private_job(job_file, REQUIRED_KEYS)
    assert not job_file.exists()


def test_a_value_that_is_not_text_is_an_error(paths: RuntimePaths) -> None:
    job_file = paths.root / "example-job-numeric.json"
    job_file.write_text('{"recording": "/r.mka", "language": 3}', encoding="utf-8")
    with pytest.raises(JobFileError):
        take_private_job(job_file, REQUIRED_KEYS)
    assert not job_file.exists()


def take_job_text(paths: RuntimePaths, job_text: str) -> str:
    """Write a job file holding ``job_text``, and return the error taking it gives."""
    job_file = paths.root / "example-job-written-by-hand.json"
    job_file.write_text(job_text, encoding="utf-8")
    with pytest.raises(JobFileError) as raised:
        take_private_job(job_file, REQUIRED_KEYS)
    return str(raised.value)


@pytest.mark.parametrize("job_text", ["3", "null", '"text"', "[]"])
def test_a_job_that_is_not_an_object_is_said_to_hold_no_job(paths: RuntimePaths, job_text: str) -> None:
    # This used to say "'int' object is not subscriptable" and the like, in the transcription's critical notice.
    assert take_job_text(paths, job_text) == "the job file does not hold a job"


def test_a_missing_key_is_named(paths: RuntimePaths) -> None:
    assert take_job_text(paths, '{"recording": "/r.mka"}') == 'the job file has no "language"'


def test_a_job_file_that_cannot_be_opened_for_writing_leaves_nothing_behind(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse_to_open(*_arguments: object, **_options: object) -> None:
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(os, "fdopen", refuse_to_open)
    descriptors_open_before = sorted(os.listdir(OPEN_DESCRIPTORS_FOLDER))
    with pytest.raises(OSError, match="Too many open files"):
        write_private_job(paths, JOB_PREFIX, JOB_FIELDS)
    assert sorted(os.listdir(OPEN_DESCRIPTORS_FOLDER)) == descriptors_open_before
    assert list(paths.root.iterdir()) == []


def test_a_discarded_job_file_is_deleted(paths: RuntimePaths) -> None:
    job_file = write_private_job(paths, JOB_PREFIX, JOB_FIELDS)
    discard_private_job(job_file)
    assert list(paths.root.iterdir()) == []


def test_discarding_a_job_file_that_is_gone_says_nothing(paths: RuntimePaths, caplog: pytest.LogCaptureFixture) -> None:
    discard_private_job(paths.root / f"{JOB_PREFIX}gone.json")
    assert caplog.records == []


def test_a_job_file_that_cannot_be_discarded_is_warned_of_without_raising(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_file = write_private_job(paths, JOB_PREFIX, JOB_FIELDS)

    def refuse_to_delete(path: Path, missing_ok: bool = False) -> None:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))

    monkeypatch.setattr(Path, "unlink", refuse_to_delete)
    discard_private_job(job_file)
    (warning,) = [record for record in caplog.records if record.levelno == logging.WARNING]
    assert str(job_file) in warning.getMessage()
    assert JOB_FIELDS["recording"] not in warning.getMessage()
