"""The listening-copy job: what the listening-copy unit is given, handed over privately."""

from __future__ import annotations

import errno
import json
import logging
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from duotape.button_notice import ButtonNotice
from duotape.job_files import JobFileError, write_private_job
from duotape.listening_copy_job import (
    FOLDER_KEY,
    JOB_FILE_PREFIX,
    RECORDING_KEY,
    SAVED_BODY_KEY,
    SAVED_ICON_KEY,
    SAVED_NOTIFICATION_ID_KEY,
    SAVED_SUMMARY_KEY,
    SAVED_URGENCY_KEY,
    ListeningCopyJob,
    launch_listening_copy_unit,
    take_listening_copy_job,
)
from duotape.notifications import Urgency
from duotape.package_data import ICON_APP, ICON_RECORDING, ICON_WARNING
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import (
    BACKGROUND_JOB_NICENESS,
    LISTENING_COPY_UNIT_PREFIX,
    UnitError,
    UnitStarter,
    job_unit_name,
)
from fakes import FAKE_LAUNCHER as LAUNCHER
from fakes import FakeLoadedUnits, FakeUnitStarter, launched_unit

FOLDER = Path("/home/user/Documents/Recordings/2026-11-26_1000_board-call")
RECORDING = FOLDER / "2026-11-26_1000_board-call.mka"
SAVED_NOTICE = ButtonNotice("Saved 00:42", f"The problem & more\n{FOLDER}", ICON_APP, Urgency.NORMAL, replaces_id=4242)
JOB = ListeningCopyJob(RECORDING, FOLDER, SAVED_NOTICE)


def test_the_unit_command_holds_only_the_job_file(paths: RuntimePaths) -> None:
    start_unit = FakeUnitStarter()
    launch_listening_copy_unit(JOB, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit)
    ((unit, command, options),) = start_unit.started
    assert unit.startswith(LISTENING_COPY_UNIT_PREFIX)
    assert not any("board" in argument for argument in command)
    assert command[:3] == [str(LAUNCHER), "_listening-copy", "--job"]
    assert len(command) == 4
    assert f"Nice={BACKGROUND_JOB_NICENESS}" in options["properties"]  # type: ignore[operator]


def test_the_job_file_holds_the_recording_the_folder_and_the_raw_saved_notice(paths: RuntimePaths) -> None:
    start_unit = FakeUnitStarter()
    is_started = launch_listening_copy_unit(JOB, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit)
    assert is_started is True
    job_file = Path(start_unit.started[0][1][3])
    assert json.loads(job_file.read_text(encoding="utf-8")) == {
        "recording": str(RECORDING),
        "folder": str(FOLDER),
        "saved_summary": "Saved 00:42",
        "saved_body": f"The problem & more\n{FOLDER}",
        "saved_icon": ICON_APP,
        "saved_urgency": "1",
        "saved_notification_id": "4242",
    }
    assert job_file.stat().st_mode & 0o777 == 0o600


def test_a_unit_that_cannot_start_leaves_no_job_file(paths: RuntimePaths) -> None:
    start_unit = FakeUnitStarter(refusal=UnitError("could not start the unit"))
    is_unit_loaded = FakeLoadedUnits(set())
    with pytest.raises(UnitError):
        launch_listening_copy_unit(
            JOB,
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=start_unit,
            is_unit_loaded=is_unit_loaded,
        )
    assert len(is_unit_loaded.asked) == 1
    assert list(paths.root.iterdir()) == []


def make_job(
    parent: Path, folder_name: str = "2026-11-26_1000_board-call", *, has_recording: bool = True
) -> ListeningCopyJob:
    folder = parent / folder_name
    folder.mkdir(mode=0o700)
    recording = folder / f"{folder_name}.mka"
    recording.write_bytes(b"flac")
    return ListeningCopyJob(recording if has_recording else None, folder, SAVED_NOTICE)


@pytest.mark.parametrize("has_recording", [True, False])
def test_the_listening_copy_unit_is_named_after_its_meeting_folder(
    tmp_path: Path, paths: RuntimePaths, has_recording: bool
) -> None:
    # One name for one folder, so systemd never runs two listening copies of one recording; a job without a
    # recording (only the buttons) is named after its folder too.
    job = make_job(tmp_path, has_recording=has_recording)
    another_job = make_job(tmp_path, "2026-11-26_1100_board-call", has_recording=has_recording)
    first_unit = launched_unit(launch_listening_copy_unit, job, paths=paths, now_s=1000.0)
    assert first_unit.startswith(LISTENING_COPY_UNIT_PREFIX)
    assert launched_unit(launch_listening_copy_unit, job, paths=paths, now_s=2000.0) == first_unit
    assert launched_unit(launch_listening_copy_unit, another_job, paths=paths, now_s=1000.0) != first_unit


def test_a_refusal_while_the_folders_listening_copy_runs_starts_nothing_and_says_nothing(
    tmp_path: Path, paths: RuntimePaths
) -> None:
    job = make_job(tmp_path)
    running_unit = launched_unit(launch_listening_copy_unit, job, paths=paths, now_s=1000.0)
    for job_file in paths.root.iterdir():
        job_file.unlink()
    start_unit = FakeUnitStarter(refusal=UnitError(f"could not start {running_unit}: Unit already exists"))
    is_unit_loaded = FakeLoadedUnits({running_unit})
    is_started = launch_listening_copy_unit(
        job, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit, is_unit_loaded=is_unit_loaded
    )
    assert is_started is False
    assert is_unit_loaded.asked == [running_unit]
    assert list(paths.root.iterdir()) == []


def test_a_refusal_whose_unit_cannot_be_looked_up_is_raised(tmp_path: Path, paths: RuntimePaths) -> None:
    job = make_job(tmp_path)
    start_unit = FakeUnitStarter(refusal=UnitError("could not start the unit: refused"))

    def fail_to_answer(_unit: str) -> bool:
        raise UnitError("systemctl did not answer within 15 s")

    with pytest.raises(UnitError, match="refused"):
        launch_listening_copy_unit(
            job, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit, is_unit_loaded=fail_to_answer
        )
    assert list(paths.root.iterdir()) == []


def test_the_job_round_trips_the_saved_notice(tmp_path: Path, paths: RuntimePaths) -> None:
    start_unit = FakeUnitStarter()
    launch_listening_copy_unit(JOB, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit)
    job_file = Path(start_unit.started[0][1][3])
    assert take_listening_copy_job(job_file) == JOB
    assert not job_file.exists()


@pytest.mark.parametrize("urgency", list(Urgency))
def test_every_urgency_round_trips(paths: RuntimePaths, urgency: Urgency) -> None:
    notice = ButtonNotice("Saved 00:42", "body", ICON_WARNING, urgency, replaces_id=7)
    job = ListeningCopyJob(RECORDING, FOLDER, notice)
    start_unit = FakeUnitStarter()
    launch_listening_copy_unit(job, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit)
    assert take_listening_copy_job(Path(start_unit.started[0][1][3])) == job


def test_a_job_without_a_recording_means_no_copy_to_make(paths: RuntimePaths) -> None:
    job = ListeningCopyJob(None, FOLDER, SAVED_NOTICE)
    start_unit = FakeUnitStarter()
    launch_listening_copy_unit(job, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit)
    job_file = Path(start_unit.started[0][1][3])
    assert json.loads(job_file.read_text(encoding="utf-8"))["recording"] == ""
    taken_job = take_listening_copy_job(job_file)
    assert taken_job.recording is None and taken_job == job


def test_a_missing_job_is_an_error(paths: RuntimePaths) -> None:
    with pytest.raises(JobFileError):
        take_listening_copy_job(paths.root / "listening-copy-job-gone.json")


def test_a_unit_whose_command_cannot_run_leaves_no_job_file(paths: RuntimePaths) -> None:
    def fail_to_run(unit: str, command: Sequence[str], **_options: object) -> None:
        raise FileNotFoundError("systemd-run")

    with pytest.raises(FileNotFoundError):
        launch_listening_copy_unit(JOB, paths=paths, launcher=LAUNCHER, environment={}, start_unit=fail_to_run)
    assert list(paths.root.iterdir()) == []


def test_an_interrupt_while_the_unit_is_named_leaves_no_job_file(paths: RuntimePaths) -> None:
    # FOLDER does not exist, so the unit is named after the time, which is where the interrupt comes.
    interrupt = KeyboardInterrupt()

    def interrupt_the_clock() -> float:
        raise interrupt

    with pytest.raises(KeyboardInterrupt) as raised:
        launch_listening_copy_unit(
            JOB,
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=FakeUnitStarter(),
            is_unit_loaded=FakeLoadedUnits(set()),
            wall_clock=interrupt_the_clock,
        )
    assert raised.value is interrupt
    assert list(paths.root.iterdir()) == []


def assert_the_deletion_was_warned_of_without_the_meeting(caplog: pytest.LogCaptureFixture) -> None:
    warnings = [record.getMessage() for record in caplog.records if record.levelno == logging.WARNING]
    assert any(JOB_FILE_PREFIX in warning for warning in warnings)
    for warning in warnings:
        assert str(FOLDER) not in warning and str(RECORDING) not in warning


@pytest.mark.usefixtures("job_files_cannot_be_deleted")
@pytest.mark.parametrize(
    "failure_to_start",
    [
        UnitError("could not start the unit: refused"),
        PermissionError(errno.EACCES, "Permission denied", "systemd-run"),
        BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable"),
        KeyboardInterrupt(),
    ],
    ids=["refused", "not-executable", "fork-fails", "interrupt"],
)
def test_a_job_file_that_cannot_be_deleted_does_not_hide_why_the_unit_did_not_start(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture, failure_to_start: BaseException
) -> None:
    def fail_to_start(unit: str, command: Sequence[str], **_options: object) -> None:
        raise failure_to_start

    with pytest.raises(type(failure_to_start)) as raised:
        launch_listening_copy_unit(
            JOB,
            paths=paths,
            launcher=LAUNCHER,
            environment={},
            start_unit=fail_to_start,
            is_unit_loaded=FakeLoadedUnits(set()),
        )
    assert raised.value is failure_to_start
    assert_the_deletion_was_warned_of_without_the_meeting(caplog)


@pytest.mark.usefixtures("job_files_cannot_be_deleted")
def test_a_job_file_that_cannot_be_deleted_after_a_refusal_while_the_copy_runs_starts_nothing(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    def every_unit_is_loaded(_unit: str) -> bool:
        return True

    start_unit = FakeUnitStarter(refusal=UnitError("could not start the unit: Unit already exists"))
    is_started = launch_listening_copy_unit(
        JOB, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit, is_unit_loaded=every_unit_is_loaded
    )
    assert is_started is False
    assert_the_deletion_was_warned_of_without_the_meeting(caplog)


def complete_job_fields() -> dict[str, str]:
    return {
        RECORDING_KEY: str(RECORDING),
        FOLDER_KEY: str(FOLDER),
        SAVED_SUMMARY_KEY: "Saved 00:42",
        SAVED_BODY_KEY: "body",
        SAVED_ICON_KEY: ICON_APP,
        SAVED_URGENCY_KEY: "1",
        SAVED_NOTIFICATION_ID_KEY: "4242",
    }


@pytest.mark.parametrize(
    "key",
    [
        RECORDING_KEY,
        FOLDER_KEY,
        SAVED_SUMMARY_KEY,
        SAVED_BODY_KEY,
        SAVED_ICON_KEY,
        SAVED_URGENCY_KEY,
        SAVED_NOTIFICATION_ID_KEY,
    ],
)
def test_a_job_missing_a_field_is_refused(paths: RuntimePaths, key: str) -> None:
    fields = complete_job_fields()
    del fields[key]
    job_file = write_private_job(paths, JOB_FILE_PREFIX, fields)
    with pytest.raises(JobFileError):
        take_listening_copy_job(job_file)
    assert not job_file.exists()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        (SAVED_NOTIFICATION_ID_KEY, "four"),
        (SAVED_NOTIFICATION_ID_KEY, ""),
        (SAVED_URGENCY_KEY, "high"),
        (SAVED_URGENCY_KEY, "9"),
        (FOLDER_KEY, ""),
    ],
)
def test_a_job_with_an_unusable_value_is_refused(paths: RuntimePaths, key: str, value: str) -> None:
    job_file = write_private_job(paths, JOB_FILE_PREFIX, {**complete_job_fields(), key: value})
    with pytest.raises(JobFileError):
        take_listening_copy_job(job_file)


def test_a_job_with_a_red_icon_is_refused(paths: RuntimePaths) -> None:
    # ButtonNotice accepts any icon; red belongs to the recording states, so the unit boundary refuses it.
    job_file = write_private_job(paths, JOB_FILE_PREFIX, {**complete_job_fields(), SAVED_ICON_KEY: ICON_RECORDING})
    with pytest.raises(JobFileError, match="icon"):
        take_listening_copy_job(job_file)
    assert not job_file.exists()


# --- a job without a "Saved" notice: the catch-up's, after the next start ------------------------------------------


def test_a_job_without_a_saved_notice_round_trips(paths: RuntimePaths) -> None:
    job = ListeningCopyJob(RECORDING, FOLDER, saved_notice=None)
    start_unit = FakeUnitStarter()
    launch_listening_copy_unit(job, paths=paths, launcher=LAUNCHER, environment={}, start_unit=start_unit)
    job_file = Path(start_unit.started[0][1][3])
    assert json.loads(job_file.read_text(encoding="utf-8")) == {
        "recording": str(RECORDING),
        "folder": str(FOLDER),
        "saved_summary": "",
        "saved_body": "",
        "saved_icon": "",
        "saved_urgency": "",
        "saved_notification_id": "0",
    }
    assert take_listening_copy_job(job_file) == job


def test_a_job_without_a_saved_summary_that_names_a_notification_is_refused(paths: RuntimePaths) -> None:
    fields = {**complete_job_fields(), SAVED_SUMMARY_KEY: ""}
    job_file = write_private_job(paths, JOB_FILE_PREFIX, fields)
    with pytest.raises(JobFileError, match="Saved"):
        take_listening_copy_job(job_file)
    assert not job_file.exists()


def test_a_job_without_a_saved_summary_has_no_notice_whatever_its_other_fields(paths: RuntimePaths) -> None:
    fields = {
        **complete_job_fields(),
        SAVED_SUMMARY_KEY: "",
        SAVED_ICON_KEY: "",
        SAVED_URGENCY_KEY: "",
        SAVED_NOTIFICATION_ID_KEY: "0",
    }
    job_file = write_private_job(paths, JOB_FILE_PREFIX, fields)
    assert take_listening_copy_job(job_file) == ListeningCopyJob(RECORDING, FOLDER, saved_notice=None)


# --- the launch, pinned exactly: unit, argv, settings, journal line, and when the job file goes ----------------------

LAUNCH_WALL_CLOCK_S = 1000.0
LISTENING_COPY_ENVIRONMENT = {"WAYLAND_DISPLAY": "wayland-0"}


# Naming the unit may report the folder's filesystem (some tell no inode generation), depending on where tests run.
UNIT_NAMING_LOGGER = "duotape.folder_identity"


def records_of_the_launch(caplog: pytest.LogCaptureFixture) -> list[tuple[str, int, str]]:
    """Return every captured ``(logger, level, message)`` but the unit naming's report on the folder's filesystem."""
    return [record for record in caplog.record_tuples if record[0] != UNIT_NAMING_LOGGER]


def launch_pinned_job(
    job: ListeningCopyJob,
    paths: RuntimePaths,
    start_unit: UnitStarter,
    is_unit_loaded: Callable[[str], bool] | None = None,
) -> bool:
    """Launch ``job`` with a fixed clock and environment, and the given stand-ins (``None``: no unit is loaded)."""
    return launch_listening_copy_unit(
        job,
        paths=paths,
        launcher=LAUNCHER,
        environment=LISTENING_COPY_ENVIRONMENT,
        start_unit=start_unit,
        is_unit_loaded=is_unit_loaded or FakeLoadedUnits(set()),
        wall_clock=lambda: LAUNCH_WALL_CLOCK_S,
    )


def test_the_listening_copy_unit_is_started_with_exactly_its_name_argv_and_settings(
    tmp_path: Path, paths: RuntimePaths
) -> None:
    job = make_job(tmp_path)
    start_unit = FakeUnitStarter()
    assert launch_pinned_job(job, paths, start_unit) is True
    (job_file,) = paths.root.iterdir()
    ((unit, command, options),) = start_unit.started
    assert unit == job_unit_name("duotape-listening-copy-", job.folder)
    assert command == [str(LAUNCHER), "_listening-copy", "--job", str(job_file)]
    assert options == {
        "properties": ["Nice=10"],
        "environment": LISTENING_COPY_ENVIRONMENT,
        "description": "duotape listening copy",
    }


def test_a_listening_copy_unit_named_after_the_time_is_named_exactly(paths: RuntimePaths) -> None:
    # FOLDER does not exist, so the unit is named after the clock.
    start_unit = FakeUnitStarter()
    launch_pinned_job(JOB, paths, start_unit)
    assert start_unit.started[0][0] == "duotape-listening-copy-1000"


def test_a_started_listening_copy_unit_keeps_its_job_file(tmp_path: Path, paths: RuntimePaths) -> None:
    start_unit = FakeUnitStarter()
    launch_pinned_job(make_job(tmp_path), paths, start_unit)
    (job_file,) = paths.root.iterdir()
    assert job_file.name.startswith(JOB_FILE_PREFIX)
    assert str(job_file) == start_unit.started[0][1][3]


def test_a_refusal_while_the_listening_copy_runs_is_journaled_exactly_after_its_job_file_is_gone(
    tmp_path: Path, paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    job = make_job(tmp_path)
    unit = job_unit_name(LISTENING_COPY_UNIT_PREFIX, job.folder)
    job_files_when_asked: list[list[Path]] = []

    def is_unit_loaded(asked_unit: str) -> bool:
        job_files_when_asked.append(list(paths.root.iterdir()))
        return asked_unit == unit

    start_unit = FakeUnitStarter(refusal=UnitError(f"could not start {unit}: Unit already exists"))
    with caplog.at_level(logging.INFO):
        is_started = launch_pinned_job(job, paths, start_unit, is_unit_loaded)
    assert is_started is False
    assert job_files_when_asked == [[]]
    assert records_of_the_launch(caplog) == [
        (
            "duotape.listening_copy_job",
            logging.INFO,
            f"{unit} already runs; the folder's listening copy is not started twice",
        )
    ]


def test_a_refusal_while_no_listening_copy_runs_raises_the_refusal_itself_after_its_job_file_is_gone(
    tmp_path: Path, paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    job_files_when_asked: list[list[Path]] = []

    def is_unit_loaded(_unit: str) -> bool:
        job_files_when_asked.append(list(paths.root.iterdir()))
        return False

    refusal = UnitError("could not start the unit: Transaction is destructive")
    with caplog.at_level(logging.INFO), pytest.raises(UnitError) as raised:
        launch_pinned_job(make_job(tmp_path), paths, FakeUnitStarter(refusal=refusal), is_unit_loaded)
    assert raised.value is refusal
    assert job_files_when_asked == [[]]
    assert list(paths.root.iterdir()) == []
    assert records_of_the_launch(caplog) == []


@pytest.mark.parametrize(
    "failure_to_start",
    [PermissionError(errno.EACCES, "Permission denied", "systemd-run"), KeyboardInterrupt()],
    ids=["os-error", "interrupt"],
)
def test_a_listening_copy_unit_that_fails_to_start_otherwise_raises_as_is_and_asks_nothing(
    tmp_path: Path, paths: RuntimePaths, failure_to_start: BaseException
) -> None:
    def fail_to_start(unit: str, command: Sequence[str], **_options: object) -> None:
        raise failure_to_start

    is_unit_loaded = FakeLoadedUnits(set())
    with pytest.raises(type(failure_to_start)) as raised:
        launch_pinned_job(make_job(tmp_path), paths, fail_to_start, is_unit_loaded)
    assert raised.value is failure_to_start
    assert is_unit_loaded.asked == []
    assert list(paths.root.iterdir()) == []
