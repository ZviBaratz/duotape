from __future__ import annotations

import stat
from pathlib import Path

from duotape.runtime_paths import RuntimePaths
from duotape.session_state import (
    SessionPhase,
    SessionStatus,
    consume_stop_request,
    is_debounced,
    read_status,
    record_toggle,
    request_stop_without_transcription,
    toggle_lock,
    write_status,
)


def make_status() -> SessionStatus:
    return SessionStatus(
        phase=SessionPhase.RECORDING,
        mode="audio",
        started_at="2026-11-24T14:00:00",
        folder="/r/2026-11-24_1400_meeting",
        microphone="alsa_input.mic",
        speaker="alsa_output.speaker",
        warnings=["mic-silent"],
    )


def test_status_roundtrip_and_mode(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    write_status(status_file, make_status())
    loaded = read_status(status_file)
    assert loaded is not None
    assert loaded.phase is SessionPhase.RECORDING
    assert loaded.warnings == ["mic-silent"]
    assert loaded.updated_at
    assert stat.S_IMODE(status_file.stat().st_mode) == 0o600


def test_a_discard_request_survives_a_status_round_trip(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    status = make_status()
    assert status.is_discard_requested is False
    status.is_discard_requested = True
    write_status(status_file, status)
    loaded = read_status(status_file)
    assert loaded is not None
    assert loaded.is_discard_requested is True


def test_a_status_file_without_the_discard_flag_reads_as_not_requested(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    status_file.write_text(
        '{"phase": "recording", "mode": "audio", "started_at": "t", "folder": "/r"}', encoding="utf-8"
    )
    loaded = read_status(status_file)
    assert loaded is not None
    assert loaded.is_discard_requested is False


def test_whether_obs_was_asked_to_record_survives_a_status_round_trip(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    status = make_status()
    assert status.is_obs_asked_to_record is False
    status.is_obs_asked_to_record = True
    write_status(status_file, status)
    loaded = read_status(status_file)
    assert loaded is not None
    assert loaded.is_obs_asked_to_record is True


def test_a_status_file_without_the_obs_flag_reads_as_never_asked(tmp_path: Path) -> None:
    # Written by a duotape from before the flag: it still reads, as a session whose OBS was never asked to record.
    status_file = tmp_path / "status.json"
    status_file.write_text(
        '{"phase": "stopping", "mode": "audio", "started_at": "t", "folder": "/r", "is_discard_requested": true}',
        encoding="utf-8",
    )
    loaded = read_status(status_file)
    assert loaded is not None
    assert loaded.is_obs_asked_to_record is False


def test_read_status_malformed_returns_none(tmp_path: Path) -> None:
    status_file = tmp_path / "status.json"
    assert read_status(status_file) is None
    status_file.write_text('{"phase": "dancing"}', encoding="utf-8")
    assert read_status(status_file) is None
    status_file.write_text("not json", encoding="utf-8")
    assert read_status(status_file) is None


def test_only_a_toggle_within_the_debounce_window_counts_as_a_bounce(tmp_path: Path) -> None:
    stamp_file = tmp_path / "toggle.stamp"
    assert not is_debounced(stamp_file, 100.0)
    record_toggle(stamp_file, 100.0)
    assert is_debounced(stamp_file, 101.5)
    assert not is_debounced(stamp_file, 102.5)


def test_toggle_lock_is_reentrant_across_calls(tmp_path: Path) -> None:
    lock_file = tmp_path / "toggle.lock"
    with toggle_lock(lock_file):
        assert lock_file.exists()
    with toggle_lock(lock_file):
        pass


def test_a_request_to_stop_without_transcribing_applies_to_one_stop_only(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path)
    assert consume_stop_request(paths) is True
    request_stop_without_transcription(paths)
    assert consume_stop_request(paths) is False
    assert consume_stop_request(paths) is True
