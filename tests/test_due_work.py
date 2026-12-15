"""The marks of work due in a meeting folder: a transcript or a listening copy that a job has yet to make."""

from __future__ import annotations

import errno
import json
import logging
import os
import stat
from collections.abc import Callable
from pathlib import Path

import pytest

from duotape.due_work import (
    DUE_MARK_VERSION,
    LISTENING_COPY_DUE_MARK_NAME,
    MAX_DUE_MARK_BYTES,
    TRANSCRIPT_DUE_MARK_NAME,
    DueKind,
    DueMark,
    InvalidMark,
    UnknownVersion,
    clear_due_mark,
    count_attempt,
    due_recording,
    read_due_mark,
    touch_a_mark_without_costing_the_job,
    write_due_mark,
)

MEETING_FOLDER_NAME = "2026-12-05_1200_board-call"
RECORDING_NAME = f"{MEETING_FOLDER_NAME}.mka"
TRANSCRIPT_MARK = DueMark(RECORDING_NAME, language="en", attempts=0)
LISTENING_COPY_MARK = DueMark(RECORDING_NAME, attempts=0)
MARK_NAMES = {DueKind.TRANSCRIPT: TRANSCRIPT_DUE_MARK_NAME, DueKind.LISTENING_COPY: LISTENING_COPY_DUE_MARK_NAME}
# A name no file can have: a lone surrogate that is not one of the escapes os.fsdecode makes of undecodable bytes,
# as a hand-edited mark's JSON can hold ("\ud800").
UNENCODABLE_RECORDING_NAME = "\ud800.mka"
# A valid transcript mark's fields, as a test changes them one at a time.
VALID_TRANSCRIPT_FIELDS = {"version": DUE_MARK_VERSION, "recording": RECORDING_NAME, "language": "en", "attempts": 1}
# A logger of the test's own, to show the helper logs on the logger it is given and on no other.
MARK_FAILURE_LOGGER_NAME = "duotape.test_due_work"
MARK_FAILURE_TEMPLATE = "cannot touch the %s mark"


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    meeting_folder = tmp_path / "Recordings" / MEETING_FOLDER_NAME
    meeting_folder.mkdir(parents=True, mode=0o700)
    return meeting_folder


def write_mark_text(folder: Path, kind: DueKind, text: str) -> Path:
    """Write a mark's file by hand, as a broken or foreign writer would; return it."""
    mark_file = folder / MARK_NAMES[kind]
    mark_file.write_text(text, encoding="utf-8")
    return mark_file


def write_transcript_fields(folder: Path, **changes: object) -> None:
    """Write a transcript mark holding the valid fields with ``changes``; a change to None removes that field."""
    fields = {**VALID_TRANSCRIPT_FIELDS, **changes}
    present_fields = {key: value for key, value in fields.items() if value is not None}
    write_mark_text(folder, DueKind.TRANSCRIPT, json.dumps(present_fields))


@pytest.mark.parametrize(
    ("kind", "mark"), [(DueKind.TRANSCRIPT, TRANSCRIPT_MARK), (DueKind.LISTENING_COPY, LISTENING_COPY_MARK)]
)
def test_a_written_mark_reads_back(folder: Path, kind: DueKind, mark: DueMark) -> None:
    write_due_mark(folder, kind, mark)
    assert read_due_mark(folder, kind) == mark


def test_each_kind_has_a_hidden_mark_of_its_own(folder: Path) -> None:
    write_due_mark(folder, DueKind.TRANSCRIPT, TRANSCRIPT_MARK)
    write_due_mark(folder, DueKind.LISTENING_COPY, LISTENING_COPY_MARK)
    assert sorted(path.name for path in folder.iterdir()) == [
        LISTENING_COPY_DUE_MARK_NAME,
        TRANSCRIPT_DUE_MARK_NAME,
    ]
    assert all(name.startswith(".") for name in MARK_NAMES.values())
    clear_due_mark(folder, DueKind.TRANSCRIPT)
    assert read_due_mark(folder, DueKind.LISTENING_COPY) == LISTENING_COPY_MARK


def test_a_mark_is_owner_only(folder: Path) -> None:
    write_due_mark(folder, DueKind.TRANSCRIPT, TRANSCRIPT_MARK)
    assert stat.S_IMODE((folder / TRANSCRIPT_DUE_MARK_NAME).stat().st_mode) == 0o600


def test_a_mark_is_replaced_whole_never_rewritten_in_place(folder: Path) -> None:
    write_due_mark(folder, DueKind.TRANSCRIPT, TRANSCRIPT_MARK)
    mark_file = folder / TRANSCRIPT_DUE_MARK_NAME
    earlier_copy = folder.parent / "earlier-mark"
    os.link(mark_file, earlier_copy)  # a second name for the file as it was
    earlier_text = earlier_copy.read_text(encoding="utf-8")
    write_due_mark(folder, DueKind.TRANSCRIPT, DueMark(RECORDING_NAME, language="de", attempts=2))
    # The old file was replaced by a new one in a rename, so a reader sees one or the other, never half of either.
    assert earlier_copy.read_text(encoding="utf-8") == earlier_text
    assert read_due_mark(folder, DueKind.TRANSCRIPT) == DueMark(RECORDING_NAME, language="de", attempts=2)
    assert sorted(path.name for path in folder.iterdir()) == [TRANSCRIPT_DUE_MARK_NAME]


def test_the_mark_holds_the_recordings_name_and_no_path(folder: Path) -> None:
    write_due_mark(folder, DueKind.TRANSCRIPT, TRANSCRIPT_MARK)
    mark_text = (folder / TRANSCRIPT_DUE_MARK_NAME).read_text(encoding="utf-8")
    assert json.loads(mark_text) == {
        "version": DUE_MARK_VERSION,
        "recording": RECORDING_NAME,
        "language": "en",
        "attempts": 0,
    }
    assert "/" not in mark_text


def test_a_listening_copy_mark_holds_no_language(folder: Path) -> None:
    write_due_mark(folder, DueKind.LISTENING_COPY, LISTENING_COPY_MARK)
    mark_fields = json.loads((folder / LISTENING_COPY_DUE_MARK_NAME).read_text(encoding="utf-8"))
    assert "language" not in mark_fields


@pytest.mark.parametrize(
    ("kind", "mark"),
    [
        (DueKind.TRANSCRIPT, DueMark(f"../{RECORDING_NAME}", language="en")),
        (DueKind.TRANSCRIPT, DueMark(str(Path("/home/user/Recordings") / RECORDING_NAME), language="en")),
        (DueKind.TRANSCRIPT, DueMark("", language="en")),
        (DueKind.TRANSCRIPT, DueMark("..", language="en")),
        (DueKind.TRANSCRIPT, DueMark(RECORDING_NAME)),
        (DueKind.TRANSCRIPT, DueMark(RECORDING_NAME, language="English")),
        (DueKind.TRANSCRIPT, DueMark(RECORDING_NAME, language="en", attempts=-1)),
        (DueKind.LISTENING_COPY, DueMark(RECORDING_NAME, language="en")),
        (DueKind.TRANSCRIPT, DueMark(UNENCODABLE_RECORDING_NAME, language="en")),
    ],
)
def test_a_mark_that_could_not_be_read_back_is_never_written(folder: Path, kind: DueKind, mark: DueMark) -> None:
    with pytest.raises(ValueError, match="not a valid"):
        write_due_mark(folder, kind, mark)
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("kind", list(DueKind))
def test_a_missing_mark_reads_as_absent(folder: Path, kind: DueKind) -> None:
    assert read_due_mark(folder, kind) is None


def test_a_mark_in_a_missing_folder_reads_as_absent(tmp_path: Path) -> None:
    assert read_due_mark(tmp_path / "deleted-meeting", DueKind.TRANSCRIPT) is None


@pytest.mark.parametrize(
    "mark_text",
    [
        "{",  # cut short
        "[]",  # not an object
        '"due"',
        "\udcff",  # not UTF-8 (written as surrogate escapes below)
        "[" * MAX_DUE_MARK_BYTES,  # nested deeper than the parser goes
    ],
)
def test_a_mark_that_is_not_a_json_object_is_invalid(folder: Path, mark_text: str) -> None:
    mark_file = folder / TRANSCRIPT_DUE_MARK_NAME
    mark_file.write_bytes(mark_text.encode("utf-8", errors="surrogateescape"))
    assert isinstance(read_due_mark(folder, DueKind.TRANSCRIPT), InvalidMark)


@pytest.mark.parametrize(
    "changes",
    [
        {"version": None},
        {"version": "1"},
        {"version": True},
        {"version": 0},
        {"recording": None},
        {"recording": 7},
        {"recording": "sub/meeting.mka"},
        {"recording": ".."},
        {"recording": "."},
        {"recording": ""},
        {"recording": "meeting\u0000.mka"},
        {"recording": UNENCODABLE_RECORDING_NAME},
        {"language": None},
        {"language": 7},
        {"language": "English"},
        {"attempts": None},
        {"attempts": "1"},
        {"attempts": 1.0},
        {"attempts": False},
        {"attempts": -1},
    ],
)
def test_a_mark_with_a_missing_or_wrong_field_is_invalid(folder: Path, changes: dict[str, object]) -> None:
    write_transcript_fields(folder, **changes)
    assert isinstance(read_due_mark(folder, DueKind.TRANSCRIPT), InvalidMark)


def test_a_listening_copy_mark_needs_no_language(folder: Path) -> None:
    write_mark_text(
        folder,
        DueKind.LISTENING_COPY,
        json.dumps({"version": DUE_MARK_VERSION, "recording": RECORDING_NAME, "attempts": 2}),
    )
    assert read_due_mark(folder, DueKind.LISTENING_COPY) == DueMark(RECORDING_NAME, attempts=2)


def test_a_mark_from_a_newer_duotape_reads_as_an_unknown_version(folder: Path) -> None:
    newer_version = DUE_MARK_VERSION + 1
    write_mark_text(folder, DueKind.TRANSCRIPT, json.dumps({"version": newer_version, "files": ["a", "b"]}))
    assert read_due_mark(folder, DueKind.TRANSCRIPT) == UnknownVersion(newer_version)


def test_a_mark_that_is_a_link_is_invalid(folder: Path) -> None:
    elsewhere = folder.parent / "elsewhere.json"
    elsewhere.write_text(json.dumps(VALID_TRANSCRIPT_FIELDS), encoding="utf-8")
    (folder / TRANSCRIPT_DUE_MARK_NAME).symlink_to(elsewhere)
    assert isinstance(read_due_mark(folder, DueKind.TRANSCRIPT), InvalidMark)


def test_a_mark_that_is_a_fifo_is_invalid_and_does_not_block(folder: Path) -> None:
    os.mkfifo(folder / TRANSCRIPT_DUE_MARK_NAME, 0o600)
    assert isinstance(read_due_mark(folder, DueKind.TRANSCRIPT), InvalidMark)


def test_a_mark_that_is_a_folder_is_invalid(folder: Path) -> None:
    (folder / TRANSCRIPT_DUE_MARK_NAME).mkdir()
    assert isinstance(read_due_mark(folder, DueKind.TRANSCRIPT), InvalidMark)


def test_an_oversized_mark_is_invalid(folder: Path) -> None:
    padding = " " * MAX_DUE_MARK_BYTES
    write_mark_text(folder, DueKind.TRANSCRIPT, json.dumps(VALID_TRANSCRIPT_FIELDS) + padding)
    assert isinstance(read_due_mark(folder, DueKind.TRANSCRIPT), InvalidMark)


def test_an_invalid_marks_reason_names_no_path(folder: Path) -> None:
    write_transcript_fields(folder, recording=f"{folder}/{RECORDING_NAME}")
    reading = read_due_mark(folder, DueKind.TRANSCRIPT)
    assert isinstance(reading, InvalidMark)
    assert reading.reason and "/" not in reading.reason


def test_counting_an_attempt_adds_one_and_keeps_the_rest(folder: Path) -> None:
    write_due_mark(folder, DueKind.TRANSCRIPT, TRANSCRIPT_MARK)
    assert count_attempt(folder, DueKind.TRANSCRIPT) == DueMark(RECORDING_NAME, language="en", attempts=1)
    count_attempt(folder, DueKind.TRANSCRIPT)
    assert read_due_mark(folder, DueKind.TRANSCRIPT) == DueMark(RECORDING_NAME, language="en", attempts=2)
    assert stat.S_IMODE((folder / TRANSCRIPT_DUE_MARK_NAME).stat().st_mode) == 0o600


def test_counting_an_attempt_without_a_mark_writes_none(folder: Path) -> None:
    assert count_attempt(folder, DueKind.LISTENING_COPY) is None
    assert list(folder.iterdir()) == []


@pytest.mark.parametrize("mark_text", ["{", json.dumps({"version": DUE_MARK_VERSION + 1, "attempts": 0})])
def test_counting_an_attempt_leaves_a_mark_it_cannot_read_as_it_was(folder: Path, mark_text: str) -> None:
    mark_file = write_mark_text(folder, DueKind.TRANSCRIPT, mark_text)
    assert count_attempt(folder, DueKind.TRANSCRIPT) is None
    assert mark_file.read_text(encoding="utf-8") == mark_text


def test_a_mark_can_be_cleared_twice(folder: Path) -> None:
    write_due_mark(folder, DueKind.TRANSCRIPT, TRANSCRIPT_MARK)
    clear_due_mark(folder, DueKind.TRANSCRIPT)
    clear_due_mark(folder, DueKind.TRANSCRIPT)
    assert read_due_mark(folder, DueKind.TRANSCRIPT) is None


def test_a_mark_in_a_deleted_folder_can_be_cleared(tmp_path: Path) -> None:
    clear_due_mark(tmp_path / "deleted-meeting", DueKind.LISTENING_COPY)


def test_the_due_recording_is_the_regular_file_the_mark_names(folder: Path) -> None:
    recording = folder / RECORDING_NAME
    recording.write_bytes(b"flac")
    assert due_recording(folder, TRANSCRIPT_MARK) == recording


def test_a_due_recording_that_is_gone_is_none(folder: Path) -> None:
    assert due_recording(folder, TRANSCRIPT_MARK) is None


def test_a_due_recording_that_is_a_link_is_none(folder: Path) -> None:
    elsewhere = folder.parent / "elsewhere.mka"
    elsewhere.write_bytes(b"flac")
    (folder / RECORDING_NAME).symlink_to(elsewhere)
    assert due_recording(folder, TRANSCRIPT_MARK) is None


def test_a_due_recording_that_is_a_folder_is_none(folder: Path) -> None:
    (folder / RECORDING_NAME).mkdir()
    assert due_recording(folder, TRANSCRIPT_MARK) is None


def test_a_due_recording_outside_its_folder_is_none(folder: Path) -> None:
    outside = folder.parent / RECORDING_NAME
    outside.write_bytes(b"flac")
    assert due_recording(folder, DueMark(f"../{RECORDING_NAME}", language="en")) is None


def test_a_due_recording_whose_name_no_file_can_have_is_none(folder: Path) -> None:
    assert due_recording(folder, DueMark(UNENCODABLE_RECORDING_NAME, language="en")) is None


def failing_mark_operation(error: BaseException) -> Callable[[], object]:
    """Return a mark operation that raises ``error``."""

    def mark_operation() -> object:
        raise error

    return mark_operation


def touch_a_mark(mark_operation: Callable[[], object]) -> None:
    """Touch a transcript's mark through the helper, logging on the test's own logger."""
    touch_a_mark_without_costing_the_job(
        mark_operation,
        kind=DueKind.TRANSCRIPT,
        failure_template=MARK_FAILURE_TEMPLATE,
        logger=logging.getLogger(MARK_FAILURE_LOGGER_NAME),
    )


def test_a_mark_that_cannot_be_touched_logs_only_the_reason(caplog: pytest.LogCaptureFixture) -> None:
    folder_error = PermissionError(errno.EACCES, "Permission denied", "/home/someone/2026-12-05_1200_board-call")
    with caplog.at_level(logging.DEBUG, logger=MARK_FAILURE_LOGGER_NAME):
        touch_a_mark(failing_mark_operation(folder_error))
    assert [(record.name, record.levelno, record.getMessage()) for record in caplog.records] == [
        (MARK_FAILURE_LOGGER_NAME, logging.WARNING, "cannot touch the transcript mark: Permission denied")
    ]
    assert caplog.records[0].msg == "cannot touch the %s mark: %s"
    assert caplog.records[0].args == (DueKind.TRANSCRIPT, "Permission denied")


def test_a_mark_that_fails_unexpectedly_logs_the_traceback(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=MARK_FAILURE_LOGGER_NAME):
        touch_a_mark(failing_mark_operation(ValueError("not a valid transcript mark")))
    assert [(record.name, record.levelno, record.getMessage()) for record in caplog.records] == [
        (MARK_FAILURE_LOGGER_NAME, logging.ERROR, "cannot touch the transcript mark")
    ]
    assert caplog.records[0].msg == MARK_FAILURE_TEMPLATE
    assert caplog.records[0].args == (DueKind.TRANSCRIPT,)
    exc_info = caplog.records[0].exc_info
    assert exc_info is not None
    assert isinstance(exc_info[1], ValueError)


def test_a_mark_touched_without_a_failure_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    mark_operation_calls: list[str] = []
    with caplog.at_level(logging.DEBUG, logger=MARK_FAILURE_LOGGER_NAME):
        touch_a_mark(lambda: mark_operation_calls.append("touched"))
    assert mark_operation_calls == ["touched"]
    assert caplog.records == []


def test_a_stop_signals_exit_passes_through_a_mark_and_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    # A job's stop signal becomes SystemExit, which must still end the job while it touches its mark.
    with caplog.at_level(logging.DEBUG, logger=MARK_FAILURE_LOGGER_NAME), pytest.raises(SystemExit):
        touch_a_mark(failing_mark_operation(SystemExit(143)))
    assert caplog.records == []
