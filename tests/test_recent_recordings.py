"""The tray's recent meetings: which folders count, which files each has, and how each is labelled."""

from __future__ import annotations

import os
from datetime import date, datetime
from pathlib import Path

import pytest

from duotape.recent_recordings import (
    RECENT_MEETINGS_LIMIT,
    RecentMeeting,
    list_meeting_folders,
    list_recent_meetings,
    meeting_label,
)
from duotape.recording_folder import LISTENING_COPY_SUFFIX, VIDEO_SUFFIX, recording_file
from duotape.transcript_text import TRANSCRIPT_SUFFIX

TODAY = date(2026, 12, 4)
MORE_THAN_THE_LIMIT = RECENT_MEETINGS_LIMIT + 2


def make_meeting_folder(recordings_dir: Path, name: str, *suffixes: str) -> Path:
    """Create a meeting folder named ``name`` holding an empty file for each of ``suffixes``."""
    folder = recordings_dir / name
    folder.mkdir(parents=True)
    for suffix in suffixes:
        recording_file(folder, suffix).write_bytes(b"")
    return folder


def a_meeting(started_at: datetime, title: str | None = None) -> RecentMeeting:
    """Return a meeting with no files, for the label tests."""
    return RecentMeeting(
        folder=Path("/recordings/unused"),
        started_at=started_at,
        title=title,
        listening_copy=None,
        video=None,
        transcript=None,
    )


def test_meetings_are_listed_newest_first_up_to_the_limit(tmp_path: Path) -> None:
    names = [f"2026-11-{day:02d}_0900_meeting" for day in range(1, MORE_THAN_THE_LIMIT + 1)]
    for name in names:
        make_meeting_folder(tmp_path, name)
    meetings = list_recent_meetings(tmp_path)
    assert [meeting.folder.name for meeting in meetings] == list(reversed(names))[:RECENT_MEETINGS_LIMIT]
    assert meetings[0].started_at == datetime(2026, 11, MORE_THAN_THE_LIMIT, 9, 0)


def test_the_limit_given_is_kept(tmp_path: Path) -> None:
    for day in range(1, 4):
        make_meeting_folder(tmp_path, f"2026-11-{day:02d}_0900_meeting")
    assert [meeting.folder.name for meeting in list_recent_meetings(tmp_path, limit=2)] == [
        "2026-11-03_0900_meeting",
        "2026-11-02_0900_meeting",
    ]


def test_each_meeting_notes_only_the_files_that_exist(tmp_path: Path) -> None:
    full = make_meeting_folder(
        tmp_path, "2026-12-02_0936_meeting", LISTENING_COPY_SUFFIX, VIDEO_SUFFIX, TRANSCRIPT_SUFFIX
    )
    make_meeting_folder(tmp_path, "2026-12-01_1400_weekly-sync")
    newest, oldest = list_recent_meetings(tmp_path)
    assert newest.listening_copy == recording_file(full, LISTENING_COPY_SUFFIX)
    assert newest.video == recording_file(full, VIDEO_SUFFIX)
    assert newest.transcript == recording_file(full, TRANSCRIPT_SUFFIX)
    assert (oldest.listening_copy, oldest.video, oldest.transcript) == (None, None, None)


def test_a_folder_in_place_of_a_file_is_not_noted(tmp_path: Path) -> None:
    folder = make_meeting_folder(tmp_path, "2026-12-02_0936_meeting")
    recording_file(folder, VIDEO_SUFFIX).mkdir()
    (meeting,) = list_recent_meetings(tmp_path)
    assert meeting.video is None


def test_links_are_never_listed(tmp_path: Path) -> None:
    elsewhere = make_meeting_folder(tmp_path / "elsewhere", "2026-12-03_1000_meeting", LISTENING_COPY_SUFFIX)
    recordings_dir = tmp_path / "recordings"
    recordings_dir.mkdir()
    (recordings_dir / "2026-12-03_1000_linked").symlink_to(elsewhere, target_is_directory=True)
    real = make_meeting_folder(recordings_dir, "2026-12-02_0936_meeting")
    recording_file(real, LISTENING_COPY_SUFFIX).symlink_to(recording_file(elsewhere, LISTENING_COPY_SUFFIX))
    (meeting,) = list_recent_meetings(recordings_dir)
    assert meeting.folder == real
    assert meeting.listening_copy is None


def test_foreign_entries_are_ignored(tmp_path: Path) -> None:
    make_meeting_folder(tmp_path, "2026-12-02_0936_meeting")
    make_meeting_folder(tmp_path, "My notes")
    make_meeting_folder(tmp_path, ".Trash-1000")
    make_meeting_folder(tmp_path, "2026-13-45_9999_not-a-date")
    make_meeting_folder(tmp_path, "2026-12-02_0936notes")
    (tmp_path / "2026-12-03_1000_a-file.txt").write_text("not a folder")
    assert [meeting.folder.name for meeting in list_recent_meetings(tmp_path)] == ["2026-12-02_0936_meeting"]


def test_a_missing_recordings_folder_lists_nothing(tmp_path: Path) -> None:
    assert list_recent_meetings(tmp_path / "not-made-yet") == []


def test_an_unreadable_recordings_folder_raises(tmp_path: Path) -> None:
    file_in_its_place = tmp_path / "Recordings"
    file_in_its_place.write_text("not a folder")
    with pytest.raises(NotADirectoryError):
        list_recent_meetings(file_in_its_place)


def test_the_title_comes_from_the_folder_name(tmp_path: Path) -> None:
    make_meeting_folder(tmp_path, "2026-12-02_0936_meeting")
    make_meeting_folder(tmp_path, "2026-12-01_1400_weekly-sync")
    make_meeting_folder(tmp_path, "2026-11-30_1100_ראיון-acme")
    assert [meeting.title for meeting in list_recent_meetings(tmp_path)] == [None, "weekly sync", "ראיון acme"]


def test_a_clash_suffix_is_dropped_only_when_its_base_exists(tmp_path: Path) -> None:
    make_meeting_folder(tmp_path, "2026-12-02_0936_standup")
    make_meeting_folder(tmp_path, "2026-12-02_0936_standup-2")
    make_meeting_folder(tmp_path, "2026-12-01_0900_sprint-2")
    make_meeting_folder(tmp_path, "2026-11-30_0900_meeting")
    make_meeting_folder(tmp_path, "2026-11-30_0900_meeting-2")
    meetings = list_recent_meetings(tmp_path)
    assert [(meeting.folder.name, meeting.title) for meeting in meetings] == [
        ("2026-12-02_0936_standup", "standup"),
        ("2026-12-02_0936_standup-2", "standup"),
        ("2026-12-01_0900_sprint-2", "sprint 2"),
        ("2026-11-30_0900_meeting", None),
        ("2026-11-30_0900_meeting-2", None),
    ]


def test_a_meeting_from_this_year_is_labelled_without_the_year() -> None:
    assert meeting_label(a_meeting(datetime(2026, 12, 2, 9, 36)), TODAY) == "Wed 2 Dec, 09:36"


def test_a_meeting_from_another_year_is_labelled_with_the_year() -> None:
    assert meeting_label(a_meeting(datetime(2025, 12, 31, 9, 36)), TODAY) == "Wed 31 Dec 2025, 09:36"


def test_label_with_a_title() -> None:
    assert (
        meeting_label(a_meeting(datetime(2026, 12, 1, 14, 0), "weekly sync"), TODAY) == "Tue 1 Dec, 14:00 · weekly sync"
    )


def test_a_folder_name_that_is_not_utf8_is_ignored(tmp_path: Path) -> None:
    # A Latin-1 name copied from an old drive reads back with lone surrogates, which D-Bus cannot send: listed, its
    # label would leave every menu request unanswered.
    make_meeting_folder(tmp_path, "2026-12-02_0936_meeting")
    os.mkdir(os.fsencode(tmp_path) + b"/2026-12-03_0900_r\xe9union")
    assert [meeting.folder.name for meeting in list_recent_meetings(tmp_path)] == ["2026-12-02_0936_meeting"]


# --- every meeting folder, for the catch-up of missed work ---------------------------------------------------------


def test_every_meeting_folder_is_listed_newest_first_past_the_recent_limit(tmp_path: Path) -> None:
    names = [f"2026-11-{day:02d}_0900_meeting" for day in range(1, MORE_THAN_THE_LIMIT + 1)]
    for name in names:
        make_meeting_folder(tmp_path, name)
    assert list_meeting_folders(tmp_path) == [tmp_path / name for name in reversed(names)]


def test_meeting_folders_of_one_minute_follow_their_names(tmp_path: Path) -> None:
    make_meeting_folder(tmp_path, "2026-12-02_0936_standup-2")
    make_meeting_folder(tmp_path, "2026-12-02_0936_standup")
    make_meeting_folder(tmp_path, "2026-12-03_0900")
    assert [folder.name for folder in list_meeting_folders(tmp_path)] == [
        "2026-12-03_0900",
        "2026-12-02_0936_standup",
        "2026-12-02_0936_standup-2",
    ]


def test_the_meeting_folders_are_those_the_recent_meetings_count(tmp_path: Path) -> None:
    make_meeting_folder(tmp_path, "2026-12-02_0936_meeting")
    make_meeting_folder(tmp_path, "My notes")
    make_meeting_folder(tmp_path, "2026-12-02_0936notes")
    (tmp_path / "2026-12-03_1000_a-file.txt").write_text("not a folder")
    elsewhere = make_meeting_folder(tmp_path / "elsewhere", "2026-12-04_1000_meeting")
    (tmp_path / "2026-12-04_1000_linked").symlink_to(elsewhere, target_is_directory=True)
    os.mkdir(os.fsencode(tmp_path) + b"/2026-12-03_0900_r\xe9union")
    assert list_meeting_folders(tmp_path) == [tmp_path / "2026-12-02_0936_meeting"]
    assert [meeting.folder for meeting in list_recent_meetings(tmp_path)] == list_meeting_folders(tmp_path)


def test_a_missing_recordings_folder_has_no_meeting_folders(tmp_path: Path) -> None:
    assert list_meeting_folders(tmp_path / "not-made-yet") == []


def test_listing_the_meeting_folders_of_an_unreadable_recordings_folder_raises(tmp_path: Path) -> None:
    file_in_its_place = tmp_path / "Recordings"
    file_in_its_place.write_text("not a folder")
    with pytest.raises(NotADirectoryError):
        list_meeting_folders(file_in_its_place)
