from __future__ import annotations

import math
from pathlib import Path

from duotape.level_meter import (
    SilenceTracker,
    StallTracker,
    TwoTrackStallTracker,
    latest_level_dbfs,
    levels_file_size,
    parse_rms_levels,
)

AMETADATA_SAMPLE = """frame:0    pts:0       pts_time:0
lavfi.astats.Overall.RMS_level=-23.5
frame:1    pts:48000   pts_time:1
lavfi.astats.Overall.RMS_level=-inf
"""


def test_rms_levels_are_parsed_including_negative_infinity() -> None:
    levels = parse_rms_levels(AMETADATA_SAMPLE)
    assert levels[0] == -23.5
    assert math.isinf(levels[1]) and levels[1] < 0


def test_latest_level_reads_last_value(tmp_path: Path) -> None:
    levels_file = tmp_path / "levels-me.log"
    levels_file.write_text(AMETADATA_SAMPLE + "frame:2 pts:96000 pts_time:2\nlavfi.astats.Overall.RMS_level=-40.0\n")
    assert latest_level_dbfs(levels_file) == -40.0


def test_latest_level_missing_file(tmp_path: Path) -> None:
    assert latest_level_dbfs(tmp_path / "absent.log") is None


NO_SIGNAL_DBFS = float("-inf")


def test_silence_tracker_counts_silent_or_missing_levels_until_sound() -> None:
    tracker = SilenceTracker()
    assert tracker.update(0, NO_SIGNAL_DBFS) == 0
    assert tracker.update(31, NO_SIGNAL_DBFS) == 31
    assert tracker.update(32, -40.0) == 0
    assert tracker.update(40, None) == 0
    assert tracker.update(45, None) == 5


def test_a_quiet_headset_microphone_is_not_silence() -> None:
    # A Bluetooth headset in call mode sat at -74 to -95 dBFS while its wearer listened (2026-11-24); only a dropped
    # Bluetooth link or a dead microphone gives digital zeros.
    tracker = SilenceTracker()
    for second, quiet_level_dbfs in enumerate([-79.0, -88.0, -95.0, -87.0]):
        assert tracker.update(float(second * 10), quiet_level_dbfs) == 0


def test_stall_tracker_counts_time_without_growth() -> None:
    tracker = StallTracker()
    assert tracker.update(0, None) == 0  # the meter's file does not exist yet
    assert tracker.update(5, 120) == 0
    assert tracker.update(6, 240) == 0  # still growing
    assert tracker.update(10, 240) == 4
    assert tracker.update(21, 240) == 15
    assert tracker.update(22, 360) == 0  # audio arrives again


def test_each_track_counts_the_checks_at_which_the_other_grew_since_it_last_grew() -> None:
    tracker = TwoTrackStallTracker()
    stalls = tracker.update(5, mic_size_bytes=100, far_side_size_bytes=100)
    assert (stalls.far_side_growths_since_mic_grew, stalls.mic_growths_since_far_side_grew) == (0, 0)
    tracker.update(10, mic_size_bytes=100, far_side_size_bytes=200)  # the microphone has stopped
    stalls = tracker.update(15, mic_size_bytes=100, far_side_size_bytes=300)
    assert stalls.mic_stalled_for_s == 10 and stalls.far_side_growths_since_mic_grew == 2
    assert stalls.far_side_stalled_for_s == 0 and stalls.mic_growths_since_far_side_grew == 0
    stalls = tracker.update(20, mic_size_bytes=100, far_side_size_bytes=300)  # the far side pauses: the count stands
    assert stalls.far_side_growths_since_mic_grew == 2
    stalls = tracker.update(25, mic_size_bytes=200, far_side_size_bytes=400)  # both grow: nothing is owed
    assert (stalls.far_side_growths_since_mic_grew, stalls.mic_growths_since_far_side_grew) == (0, 0)


def test_a_missing_levels_file_neither_stalls_nor_clears_the_count() -> None:
    tracker = TwoTrackStallTracker()
    for now_s, far_side_size_bytes in ((5, 100), (10, 200), (15, 300)):
        tracker.update(now_s, mic_size_bytes=100, far_side_size_bytes=far_side_size_bytes)
    stalls = tracker.update(20, mic_size_bytes=100, far_side_size_bytes=None)
    assert stalls.far_side_stalled_for_s == 0  # a meter with no file is the silence tracker's case
    assert stalls.far_side_growths_since_mic_grew == 2


def test_levels_file_size_is_its_byte_count_or_none_when_missing(tmp_path: Path) -> None:
    levels_file = tmp_path / "levels-me.log"
    assert levels_file_size(levels_file) is None
    levels_file.write_text(AMETADATA_SAMPLE)
    assert levels_file_size(levels_file) == len(AMETADATA_SAMPLE.encode())
