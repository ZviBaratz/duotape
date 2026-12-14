from __future__ import annotations

import errno
import os
import stat
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from conftest import act_like_a_fat_drive, run_as_another_user
from duotape.recording_folder import create_recording_folder, folder_started_at, recording_file, slugify_title

MEETING_START = datetime(2026, 11, 24, 14, 0)


def test_slug_handles_hebrew_and_slashes() -> None:
    assert slugify_title("ראיון / Acme: round 2") == "ראיון-acme-round-2"
    assert slugify_title("///") == "meeting"
    assert slugify_title("") == "meeting"
    assert len(slugify_title("a" * 200)) == 40


def test_slug_never_contains_path_separators_or_dots() -> None:
    slug = slugify_title("../../etc/passwd")
    assert "/" not in slug
    assert not slug.startswith(".")


def test_folder_collision_gets_suffix(tmp_path: Path) -> None:
    first_folder = create_recording_folder(tmp_path, "meeting", MEETING_START)
    second_folder = create_recording_folder(tmp_path, "meeting", MEETING_START)
    assert first_folder.name == "2026-11-24_1400_meeting"
    assert second_folder.name == "2026-11-24_1400_meeting-2"
    for folder in (first_folder, second_folder):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_recording_file_is_named_after_its_folder() -> None:
    folder = Path("/r/2026-11-24_1400_x")
    assert recording_file(folder, ".mka") == Path("/r/2026-11-24_1400_x/2026-11-24_1400_x.mka")


def test_a_folder_on_a_filesystem_without_permissions_is_still_created(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A FAT or exFAT stick refuses chmod; every start used to fail with "cannot create the recording folder".
    act_like_a_fat_drive(monkeypatch)
    folder = create_recording_folder(tmp_path / "Recordings", "weekly sync", MEETING_START)
    assert folder.is_dir()


def test_a_folder_that_fails_otherwise_is_not_left_behind(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # An error other than "this filesystem has no permissions" still fails the start, and leaves no empty folder.
    root = tmp_path / "Recordings"
    root.mkdir()
    real_chmod = os.chmod

    def fail_inside_the_meeting_folder(path: str | os.PathLike[str], mode: int, **options: Any) -> None:
        if Path(path).parent == root:
            raise OSError(errno.EIO, "Input/output error", str(path))
        real_chmod(path, mode, **options)

    monkeypatch.setattr(os, "chmod", fail_inside_the_meeting_folder)
    with pytest.raises(OSError, match="Input/output error"):
        create_recording_folder(root, "weekly sync", MEETING_START)
    assert list(root.iterdir()) == []


def test_a_recordings_folder_owned_by_someone_else_fails_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Its owner could swap the meeting folder for one of their own, so it must not be recorded into.
    root = tmp_path / "Recordings"
    root.mkdir(mode=0o777)
    act_like_a_fat_drive(monkeypatch, inside=root)
    run_as_another_user(monkeypatch)
    with pytest.raises(PermissionError):
        create_recording_folder(root, "weekly sync", MEETING_START)


def test_a_folder_name_gives_its_start_time() -> None:
    assert folder_started_at(Path("/recordings/2026-12-02_0936_meeting")) == datetime(2026, 12, 2, 9, 36)
    assert folder_started_at(Path("/recordings/notes")) is None
    assert folder_started_at(Path("/recordings/2026-12-02_09")) is None
