from __future__ import annotations

import stat
from pathlib import Path

import pytest

from conftest import act_like_a_fat_drive, run_as_another_user
from duotape.fs_utils import (
    atomic_write_text,
    ensure_private_dir,
    is_private,
    replace_file_keeping_a_backup,
    set_mode_where_supported,
)


def test_atomic_write_leaves_an_owner_only_file_and_no_temporary_file(tmp_path: Path) -> None:
    target = tmp_path / "status.json"
    atomic_write_text(target, '{"phase": "recording"}')
    assert target.read_text(encoding="utf-8") == '{"phase": "recording"}'
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert sorted(path.name for path in tmp_path.iterdir()) == ["status.json"]


def test_an_interrupted_write_leaves_no_temporary_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # A Ctrl-C during `duotape transcribe` must not leave a hidden half-written transcript behind.
    def interrupt(*_arguments: object) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("duotape.fs_utils.set_mode_where_supported", interrupt)
    with pytest.raises(KeyboardInterrupt):
        atomic_write_text(tmp_path / "meeting_transcript.md", "# transcript")
    assert list(tmp_path.iterdir()) == []


def test_atomic_write_replaces_existing(tmp_path: Path) -> None:
    target = tmp_path / "state.json"
    atomic_write_text(target, "old")
    atomic_write_text(target, "new")
    assert target.read_text(encoding="utf-8") == "new"


def test_ensure_private_dir_tightens_mode(tmp_path: Path) -> None:
    folder = tmp_path / "a" / "b"
    folder.mkdir(parents=True, mode=0o755)
    assert ensure_private_dir(folder) == folder
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700


def test_a_backup_is_owner_only_whatever_the_original_mode(tmp_path: Path) -> None:
    # OBS saves its collection group-readable, and the copy holds the screen's restore token and the recordings path.
    target = tmp_path / "Meeting.json"
    target.write_text("old", encoding="utf-8")
    target.chmod(0o664)
    assert replace_file_keeping_a_backup(target, "new") is True
    (backup,) = tmp_path.glob("Meeting.json.*.bak")
    assert backup.read_text(encoding="utf-8") == "old"
    assert stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_an_owner_only_folder_is_private(tmp_path: Path) -> None:
    folder = tmp_path / "private"
    folder.mkdir(mode=0o700)
    folder.chmod(0o700)
    assert is_private(folder) is True


@pytest.mark.parametrize("mode", [0o755, 0o750, 0o701])
def test_a_folder_others_can_enter_is_not_private(tmp_path: Path, mode: int) -> None:
    folder = tmp_path / "shared"
    folder.mkdir()
    folder.chmod(mode)
    assert is_private(folder) is False


def test_an_owner_only_file_is_written_where_chmod_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # The transcript is written this way into the meeting folder, which may be on a FAT stick.
    act_like_a_fat_drive(monkeypatch)
    target = tmp_path / "meeting_transcript.md"
    atomic_write_text(target, "# transcript")
    assert target.read_text(encoding="utf-8") == "# transcript"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_a_folder_owned_by_someone_else_is_not_private(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    folder = tmp_path / "theirs"
    folder.mkdir(mode=0o700)
    folder.chmod(0o700)
    run_as_another_user(monkeypatch)
    assert is_private(folder) is False


def test_a_refused_chmod_on_someone_elses_folder_is_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # chmod also fails with EPERM for a path one does not own, which is not a filesystem without permissions.
    folder = tmp_path / "theirs"
    folder.mkdir()
    act_like_a_fat_drive(monkeypatch)
    run_as_another_user(monkeypatch)
    with pytest.raises(PermissionError):
        set_mode_where_supported(folder, 0o700)
