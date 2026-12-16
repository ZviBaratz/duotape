"""A background job's unit start: once per job, with its job file deleted whenever no unit will read it."""

from __future__ import annotations

import errno
import logging
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from duotape.job_files import write_private_job
from duotape.job_units import start_job_unit
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import UnitError, UnitStarter
from fakes import FakeLoadedUnits, FakeUnitStarter

UNIT = "duotape-test-job-1"
COMMAND = ["/opt/duotape/bin/duotape", "_test-job"]
PROPERTIES = ["Nice=10"]
ENVIRONMENT = {"WAYLAND_DISPLAY": "wayland-0"}
DESCRIPTION = "duotape test job"
LOGGER_NAME = "duotape.test_job"
ALREADY_RUNNING_NOTE = "the job is not started twice"
JOB_FILE_PREFIX = "test-job-"


def start_test_unit(
    start_unit: UnitStarter, is_unit_loaded: Callable[[str], bool], job_file: Path | None = None
) -> bool:
    """Start the test job's unit with the given stand-ins and job file."""
    return start_job_unit(
        UNIT,
        COMMAND,
        properties=PROPERTIES,
        environment=ENVIRONMENT,
        description=DESCRIPTION,
        start_unit=start_unit,
        is_unit_loaded=is_unit_loaded,
        logger=logging.getLogger(LOGGER_NAME),
        already_running_note=ALREADY_RUNNING_NOTE,
        job_file=job_file,
    )


def write_job_file(paths: RuntimePaths) -> Path:
    return write_private_job(paths, JOB_FILE_PREFIX, {"recording": "x"})


def fail_with(failure: BaseException) -> UnitStarter:
    def fail_to_start(unit: str, command: Sequence[str], **_options: object) -> None:
        raise failure

    return fail_to_start


def test_a_started_unit_is_given_exactly_what_it_was_asked_for_and_keeps_its_job_file(paths: RuntimePaths) -> None:
    job_file = write_job_file(paths)
    start_unit = FakeUnitStarter()
    is_unit_loaded = FakeLoadedUnits(set())
    assert start_test_unit(start_unit, is_unit_loaded, job_file) is True
    assert start_unit.started == [
        (UNIT, COMMAND, {"properties": PROPERTIES, "environment": ENVIRONMENT, "description": DESCRIPTION})
    ]
    assert is_unit_loaded.asked == []
    assert job_file.exists()


@pytest.mark.parametrize("has_job_file", [True, False])
def test_a_refusal_while_the_unit_is_loaded_starts_nothing_and_journals_under_the_callers_logger(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, has_job_file: bool
) -> None:
    job_file = write_job_file(paths) if has_job_file else None
    job_files_when_asked: list[list[Path]] = []

    def is_unit_loaded(unit: str) -> bool:
        job_files_when_asked.append(list(paths.root.iterdir()))
        return unit == UNIT

    start_unit = FakeUnitStarter(refusal=UnitError(f"could not start {UNIT}: Unit already exists"))
    with caplog.at_level(logging.INFO):
        is_started = start_test_unit(start_unit, is_unit_loaded, job_file)
    assert is_started is False
    # The job file is gone before systemd is asked: whatever it answers, no unit reads this one.
    assert job_files_when_asked == [[]]
    assert caplog.record_tuples == [(LOGGER_NAME, logging.INFO, f"{UNIT} already runs; {ALREADY_RUNNING_NOTE}")]


@pytest.mark.parametrize("has_job_file", [True, False])
def test_a_refusal_while_no_unit_of_its_name_is_loaded_is_raised_itself(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, has_job_file: bool
) -> None:
    job_file = write_job_file(paths) if has_job_file else None
    refusal = UnitError("could not start the unit: Transaction is destructive")
    is_unit_loaded = FakeLoadedUnits(set())
    with caplog.at_level(logging.INFO), pytest.raises(UnitError) as raised:
        start_test_unit(FakeUnitStarter(refusal=refusal), is_unit_loaded, job_file)
    assert raised.value is refusal
    assert is_unit_loaded.asked == [UNIT]
    assert list(paths.root.iterdir()) == []
    assert caplog.record_tuples == []


def test_a_refusal_whose_unit_cannot_be_looked_up_is_raised_itself(paths: RuntimePaths) -> None:
    job_file = write_job_file(paths)
    refusal = UnitError("could not start the unit: refused")

    def fail_to_answer(_unit: str) -> bool:
        raise UnitError("systemctl did not answer within 15 s")

    with pytest.raises(UnitError) as raised:
        start_test_unit(FakeUnitStarter(refusal=refusal), fail_to_answer, job_file)
    assert raised.value is refusal
    assert list(paths.root.iterdir()) == []


@pytest.mark.parametrize("has_job_file", [True, False])
@pytest.mark.parametrize(
    "failure_to_start",
    [
        PermissionError(errno.EACCES, "Permission denied", "systemd-run"),
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
        KeyboardInterrupt(),
    ],
    ids=["not-executable", "fork-fails", "interrupt"],
)
def test_any_other_failure_to_start_is_raised_as_is_without_asking_systemd(
    paths: RuntimePaths, failure_to_start: BaseException, has_job_file: bool
) -> None:
    job_file = write_job_file(paths) if has_job_file else None
    is_unit_loaded = FakeLoadedUnits(set())
    with pytest.raises(type(failure_to_start)) as raised:
        start_test_unit(fail_with(failure_to_start), is_unit_loaded, job_file)
    assert raised.value is failure_to_start
    assert is_unit_loaded.asked == []
    assert list(paths.root.iterdir()) == []


@pytest.mark.usefixtures("job_files_cannot_be_deleted")
@pytest.mark.parametrize(
    "failure_to_start",
    [UnitError("could not start the unit: refused"), BlockingIOError(errno.EAGAIN, "Resource busy")],
    ids=["refused", "fork-fails"],
)
def test_a_job_file_that_cannot_be_deleted_is_warned_of_and_does_not_hide_the_failure(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, failure_to_start: BaseException
) -> None:
    job_file = write_job_file(paths)
    with caplog.at_level(logging.WARNING), pytest.raises(type(failure_to_start)) as raised:
        start_test_unit(fail_with(failure_to_start), FakeLoadedUnits(set()), job_file)
    assert raised.value is failure_to_start
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any(str(job_file) in warning for warning in warnings)
