from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from duotape.runtime_paths import RuntimePaths
from duotape.transcription_phase import (
    TranscriptionPhase,
    TranscriptionProgress,
    is_process_alive,
    read_live_phases,
    remove_phase,
    write_phase,
)

WAITING_AT_0936 = TranscriptionProgress(TranscriptionPhase.WAITING, "09:36")
MAKING_WITHOUT_TIME = TranscriptionProgress(TranscriptionPhase.MAKING, "")


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    root = tmp_path / "duotape"
    root.mkdir()
    return RuntimePaths(root)


def test_a_written_phase_is_read_back_and_removed(paths: RuntimePaths) -> None:
    write_phase(paths, 100, WAITING_AT_0936)
    assert stat.S_IMODE(paths.transcription_phase_file(100).stat().st_mode) == 0o600
    assert read_live_phases(paths, lambda _pid: True) == [WAITING_AT_0936]
    remove_phase(paths, 100)
    assert read_live_phases(paths, lambda _pid: True) == []


def test_removing_a_phase_that_is_not_there_is_fine(paths: RuntimePaths) -> None:
    remove_phase(paths, 100)


def test_a_phase_of_a_dead_process_is_ignored(paths: RuntimePaths) -> None:
    write_phase(paths, 100, WAITING_AT_0936)
    write_phase(paths, 200, MAKING_WITHOUT_TIME)
    assert read_live_phases(paths, lambda pid: pid == 200) == [MAKING_WITHOUT_TIME]


def test_phases_come_ordered_by_process_id(paths: RuntimePaths) -> None:
    write_phase(paths, 20, MAKING_WITHOUT_TIME)
    write_phase(paths, 3, WAITING_AT_0936)
    assert read_live_phases(paths, lambda _pid: True) == [WAITING_AT_0936, MAKING_WITHOUT_TIME]


@pytest.mark.parametrize(
    ("file_name", "content"),
    [
        ("transcription-phase-abc.json", '{"phase": "making", "recording_started": ""}'),
        ("transcription-phase-.json", '{"phase": "making", "recording_started": ""}'),
        ("transcription-phase-7.json", "not json"),
        ("transcription-phase-7.json", '{"phase": "dancing", "recording_started": ""}'),
        ("transcription-phase-7.json", '{"recording_started": ""}'),
        ("transcription-phase-7.json", '{"phase": "making", "recording_started": 936}'),
        ("transcription-phase-7.json", "[1, 2]"),
    ],
)
def test_a_bad_phase_file_is_skipped(paths: RuntimePaths, file_name: str, content: str) -> None:
    (paths.root / file_name).write_text(content, encoding="utf-8")
    write_phase(paths, 8, WAITING_AT_0936)
    assert read_live_phases(paths, lambda _pid: True) == [WAITING_AT_0936]


def test_the_liveness_check_tells_this_process_from_a_gone_one(monkeypatch: pytest.MonkeyPatch) -> None:
    assert is_process_alive(os.getpid())

    def raise_no_such_process(_pid: int, _signal: int) -> None:
        raise ProcessLookupError

    def raise_not_permitted(_pid: int, _signal: int) -> None:
        raise PermissionError

    monkeypatch.setattr("os.kill", raise_no_such_process)
    assert not is_process_alive(1)
    monkeypatch.setattr("os.kill", raise_not_permitted)
    assert is_process_alive(1)
