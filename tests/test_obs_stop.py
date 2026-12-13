"""OBS at the end of a discard: when its stop counts as confirmed, which video is this recording's, and what is said."""

from __future__ import annotations

import os
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from duotape.obs_backend import OBS_STATE_STALE_AFTER_S, ObsScriptState
from duotape.obs_stop import (
    OBS_MAY_BE_RECORDING_PROBLEM,
    OBS_STILL_OPEN_PROBLEM,
    GivenUpObs,
    VideoToDiscard,
    close_a_given_up_obs,
    decide_the_video_to_discard,
    find_the_video_of_a_given_up_obs,
    has_obs_confirmed_the_stop,
    has_the_given_up_obs_stopped_writing_this_recording,
    is_a_recording_started_by_hand,
    no_video_file_problem,
    stop_obs_for_a_discard,
    this_recordings_video,
)

RECORDING_STARTED_AT = datetime(2026, 11, 24, 15, 0)
STARTED_AT = RECORDING_STARTED_AT.isoformat(timespec="seconds")
NOW = RECORDING_STARTED_AT + timedelta(minutes=30)
ONE_HOUR_S = 3600


def obs_report(
    *, recording: bool, last_recording: Path | None = None, age_s: float = 0, started_by_duotape: bool = True
) -> ObsScriptState:
    """Return a control-script report written ``age_s`` seconds before ``NOW``."""
    written_at = int(NOW.timestamp() - age_s)
    reported_video = str(last_recording) if last_recording is not None else ""
    return ObsScriptState(True, 1, recording, started_by_duotape, reported_video, "", written_at)


def write_video(tmp_path: Path, *, is_from_before_the_start: bool = False) -> Path:
    """Write a video in OBS's folder; one from before the start belongs to another recording."""
    video = tmp_path / "Videos" / "2026-11-24 15-00-01.mkv"
    video.parent.mkdir(exist_ok=True)
    video.write_bytes(b"mkv")
    if is_from_before_the_start:
        written_s = RECORDING_STARTED_AT.timestamp() - ONE_HOUR_S
        os.utime(video, (written_s, written_s))
    return video


class FakeObsToStop:
    """An OBS backend that records what a discard asked of it, in order."""

    def __init__(
        self,
        *,
        handed_back_video: Path | None = None,
        report: ObsScriptState | None = None,
        report_after_closing: ObsScriptState | None = None,
        exits: bool = True,
        stop_failure: Exception | None = None,
        has_unit_stopped: bool = False,
    ) -> None:
        self.handed_back_video = handed_back_video
        self.report = report
        self.report_after_closing = report_after_closing if report_after_closing is not None else report
        self.exits = exits
        self.stop_failure = stop_failure
        # What systemd says of duotape's OBS unit at the end: False plays an OBS still running, or a failed query.
        self.has_unit_stopped = has_unit_stopped
        self.calls: list[str] = []

    def stop_recording(self) -> Path | None:
        self.calls.append("stop")
        if self.stop_failure is not None:
            raise self.stop_failure
        return self.handed_back_video

    def read_state(self) -> ObsScriptState | None:
        self.calls.append("read")
        return self.report

    def shutdown(self) -> bool:
        self.calls.append("shutdown")
        self.report = self.report_after_closing
        return self.exits

    def has_obs_unit_stopped(self) -> bool:
        self.calls.append("unit")
        return self.has_unit_stopped


def stop_for_a_discard(obs: FakeObsToStop, recordings_dir: Path) -> VideoToDiscard:
    return stop_obs_for_a_discard(obs, started_at=STARTED_AT, recordings_dir=recordings_dir, now=lambda: NOW)


@pytest.mark.parametrize(
    ("report", "is_confirmed"),
    [
        (None, False),
        (obs_report(recording=True), False),
        (obs_report(recording=False), True),
        (obs_report(recording=False, age_s=OBS_STATE_STALE_AFTER_S + 1), False),
    ],
    ids=["no-report", "still-recording", "stopped", "stopped-but-stale"],
)
def test_only_a_fresh_report_that_obs_stopped_confirms_the_stop(report, is_confirmed) -> None:
    assert has_obs_confirmed_the_stop(report, NOW) is is_confirmed


@pytest.mark.parametrize(
    ("report", "is_by_hand"),
    [
        (None, False),
        (obs_report(recording=True, started_by_duotape=False), True),
        (obs_report(recording=True), False),
        (obs_report(recording=False, started_by_duotape=False), False),
        (obs_report(recording=True, started_by_duotape=False, age_s=OBS_STATE_STALE_AFTER_S + 1), False),
    ],
    ids=["no-report", "recording-by-hand", "recording-for-duotape", "stopped", "recording-by-hand-but-stale"],
)
def test_only_a_fresh_report_of_a_recording_duotape_did_not_ask_for_is_one_by_hand(report, is_by_hand) -> None:
    assert is_a_recording_started_by_hand(report, NOW) is is_by_hand


def test_this_recordings_video_is_the_one_written_since_it_began(tmp_path) -> None:
    video = write_video(tmp_path)
    assert this_recordings_video(obs_report(recording=False, last_recording=video), STARTED_AT) == video


@pytest.mark.parametrize("report_names", ["no-report", "nothing", "an-earlier-video", "a-missing-file"])
def test_no_other_video_is_this_recordings(tmp_path, report_names) -> None:
    earlier_video = write_video(tmp_path, is_from_before_the_start=True)
    reports = {
        "no-report": None,
        "nothing": obs_report(recording=False),
        "an-earlier-video": obs_report(recording=False, last_recording=earlier_video),
        "a-missing-file": obs_report(recording=False, last_recording=tmp_path / "gone.mkv"),
    }
    assert this_recordings_video(reports[report_names], STARTED_AT) is None


@pytest.mark.parametrize(
    ("has_obs_confirmed", "has_exited", "expected_problems"),
    [
        (True, True, ()),
        (False, True, ()),
        (True, False, (OBS_STILL_OPEN_PROBLEM,)),
    ],
    ids=["confirmed-and-exited", "exited", "confirmed-but-open"],
)
def test_after_a_confirmed_stop_the_video_is_deleted(
    tmp_path, has_obs_confirmed, has_exited, expected_problems
) -> None:
    video = write_video(tmp_path)
    decision = decide_the_video_to_discard(
        video, has_obs_confirmed_the_stop=has_obs_confirmed, has_exited=has_exited, recordings_dir=tmp_path
    )
    assert decision == VideoToDiscard(file_to_delete=video, problems=expected_problems)


def test_after_an_unconfirmed_stop_the_video_is_only_named(tmp_path) -> None:
    video = write_video(tmp_path)
    decision = decide_the_video_to_discard(
        video, has_obs_confirmed_the_stop=False, has_exited=False, recordings_dir=tmp_path
    )
    assert decision == VideoToDiscard(file_left_unconfirmed=video)


@pytest.mark.parametrize(
    ("has_obs_confirmed", "has_exited", "problems_before_where_to_look", "problems_after"),
    [
        (False, False, (OBS_MAY_BE_RECORDING_PROBLEM,), ()),
        (False, True, (), ()),
        (True, True, (), ()),
        (True, False, (), (OBS_STILL_OPEN_PROBLEM,)),
    ],
    ids=["unconfirmed", "exited", "confirmed-and-exited", "confirmed-but-open"],
)
def test_without_a_video_the_end_says_where_to_look(
    tmp_path, has_obs_confirmed, has_exited, problems_before_where_to_look, problems_after
) -> None:
    decision = decide_the_video_to_discard(
        None, has_obs_confirmed_the_stop=has_obs_confirmed, has_exited=has_exited, recordings_dir=tmp_path
    )
    expected_problems = (*problems_before_where_to_look, no_video_file_problem(tmp_path), *problems_after)
    assert decision == VideoToDiscard(problems=expected_problems)


def test_obs_is_stopped_then_read_then_closed(tmp_path) -> None:
    video = write_video(tmp_path)
    obs = FakeObsToStop(handed_back_video=video, report=obs_report(recording=False, last_recording=video))
    assert stop_for_a_discard(obs, tmp_path) == VideoToDiscard(file_to_delete=video)
    assert obs.calls == ["stop", "read", "shutdown"]


def test_a_handed_back_video_that_does_not_exist_says_where_to_look(tmp_path) -> None:
    # As the save path does: a hand-back confirms the stop, but only a file that exists is a video to delete.
    obs = FakeObsToStop(handed_back_video=tmp_path / "gone.mkv", report=obs_report(recording=False))
    assert stop_for_a_discard(obs, tmp_path) == VideoToDiscard(problems=(no_video_file_problem(tmp_path),))


def test_a_fresh_report_that_obs_stopped_confirms_the_stop_while_obs_stays_open(tmp_path) -> None:
    video = write_video(tmp_path)
    obs = FakeObsToStop(report=obs_report(recording=False, last_recording=video), exits=False)
    decision = stop_for_a_discard(obs, tmp_path)
    assert decision == VideoToDiscard(file_to_delete=video, problems=(OBS_STILL_OPEN_PROBLEM,))


def test_a_report_from_after_closing_never_confirms_the_stop(tmp_path) -> None:
    # Once OBS was asked to close, a report that it stopped may be one it can no longer refresh.
    video = write_video(tmp_path)
    obs = FakeObsToStop(
        report=obs_report(recording=True),
        report_after_closing=obs_report(recording=False, last_recording=video),
        exits=False,
    )
    assert stop_for_a_discard(obs, tmp_path) == VideoToDiscard(file_left_unconfirmed=video)


def test_a_video_named_only_after_closing_is_found(tmp_path) -> None:
    video = write_video(tmp_path)
    obs = FakeObsToStop(
        report=obs_report(recording=True),
        report_after_closing=obs_report(recording=False, last_recording=video),
    )
    assert stop_for_a_discard(obs, tmp_path) == VideoToDiscard(file_to_delete=video)
    assert obs.calls == ["stop", "read", "shutdown", "read"]


def test_the_report_is_read_once_when_it_names_the_video_before_closing(tmp_path) -> None:
    video = write_video(tmp_path)
    obs = FakeObsToStop(report=obs_report(recording=True, last_recording=video))
    assert stop_for_a_discard(obs, tmp_path) == VideoToDiscard(file_to_delete=video)
    assert obs.calls == ["stop", "read", "shutdown"]


def test_an_earlier_video_is_never_deleted(tmp_path) -> None:
    earlier_video = write_video(tmp_path, is_from_before_the_start=True)
    obs = FakeObsToStop(report=obs_report(recording=False, last_recording=earlier_video))
    decision = stop_for_a_discard(obs, tmp_path)
    assert decision == VideoToDiscard(problems=(no_video_file_problem(tmp_path),))


def test_obs_is_closed_even_when_its_stop_fails(tmp_path) -> None:
    obs = FakeObsToStop(stop_failure=RuntimeError("the OBS unit vanished"))
    with pytest.raises(RuntimeError, match="the OBS unit vanished"):
        stop_for_a_discard(obs, tmp_path)
    assert obs.calls == ["stop", "shutdown"]


def write_users_own_recording(tmp_path: Path) -> Path:
    """Write a screen recording the user made in an OBS of their own, after this recording began."""
    users_own_recording = tmp_path / "Videos" / "my own screen recording.mkv"
    users_own_recording.parent.mkdir(exist_ok=True)
    users_own_recording.write_bytes(b"mkv")
    return users_own_recording


@pytest.mark.parametrize("has_exited", [True, False], ids=["exited", "stayed-open"])
def test_the_video_of_a_given_up_obs_is_deleted_only_once_obs_exited(tmp_path, has_exited) -> None:
    # Its report says it stopped, and is fresh: only the exit counts for an OBS that may have begun after the report.
    video = write_video(tmp_path)
    obs = FakeObsToStop(report=obs_report(recording=False, last_recording=video), exits=has_exited)
    given_up_obs = close_a_given_up_obs(obs, started_at=STARTED_AT)
    decision = find_the_video_of_a_given_up_obs(given_up_obs, recordings_dir=tmp_path, now=NOW)
    expected = VideoToDiscard(file_to_delete=video) if has_exited else VideoToDiscard(file_left_unconfirmed=video)
    assert decision == expected
    assert given_up_obs.has_a_video_to_delete is has_exited


@pytest.mark.parametrize("has_exited", [True, False], ids=["exited", "stayed-open"])
def test_a_given_up_obs_without_this_recordings_video_is_never_clean(tmp_path, has_exited) -> None:
    earlier_video = write_video(tmp_path, is_from_before_the_start=True)
    obs = FakeObsToStop(report=obs_report(recording=False, last_recording=earlier_video), exits=has_exited)
    given_up_obs = close_a_given_up_obs(obs, started_at=STARTED_AT)
    decision = find_the_video_of_a_given_up_obs(given_up_obs, recordings_dir=tmp_path, now=NOW)
    where_to_look = no_video_file_problem(tmp_path)
    expected_problems = (where_to_look,) if has_exited else (OBS_MAY_BE_RECORDING_PROBLEM, where_to_look)
    assert decision == VideoToDiscard(problems=expected_problems)
    assert not given_up_obs.has_a_video_to_delete


@pytest.mark.parametrize("has_named_its_video", [True, False], ids=["it-named-its-video", "it-named-nothing"])
def test_a_report_written_after_a_given_up_obs_exited_is_never_used(tmp_path, has_named_its_video) -> None:
    # The user records in an OBS of their own, which loads the same control script and so rewrites the report.
    video = write_video(tmp_path)
    report_at_exit = obs_report(recording=False, last_recording=video if has_named_its_video else None)
    obs = FakeObsToStop(report=report_at_exit)
    given_up_obs = close_a_given_up_obs(obs, started_at=STARTED_AT)
    obs.report = obs_report(recording=True, last_recording=write_users_own_recording(tmp_path))
    decision = find_the_video_of_a_given_up_obs(given_up_obs, recordings_dir=tmp_path, now=NOW)
    if has_named_its_video:
        assert decision == VideoToDiscard(file_to_delete=video)
    else:
        assert decision == VideoToDiscard(problems=(no_video_file_problem(tmp_path),))
    # Read once, just after the exit, and never at the discard.
    assert obs.calls == ["shutdown", "read"]


@pytest.mark.parametrize("is_running", [True, False], ids=["still-recording", "finished"])
def test_a_given_up_obs_that_stayed_open_names_only_the_video_noted_as_it_was_closed(tmp_path, is_running) -> None:
    # A later report may be another OBS's: the user records the screen by hand once told the video is unavailable. It
    # is read at the discard only to tell whether that recording runs, never for a file name.
    video = write_video(tmp_path)
    obs = FakeObsToStop(report=obs_report(recording=False, last_recording=video), exits=False)
    given_up_obs = close_a_given_up_obs(obs, started_at=STARTED_AT)
    users_own_recording = write_users_own_recording(tmp_path)
    obs.report = obs_report(recording=is_running, started_by_duotape=False, last_recording=users_own_recording)
    decision = find_the_video_of_a_given_up_obs(given_up_obs, recordings_dir=tmp_path, now=NOW)
    # While the recording by hand runs, the clip noted at the close is finished (OBS records one thing at a time).
    expected = VideoToDiscard(file_to_delete=video) if is_running else VideoToDiscard(file_left_unconfirmed=video)
    assert decision == expected
    assert not given_up_obs.has_a_video_to_delete
    # Read just after the start closed it, then once at the discard, after systemd is asked about its unit.
    assert obs.calls == ["shutdown", "read", "read", "unit"]


def given_up_obs_left_open(
    tmp_path: Path, *, has_noted_its_video: bool, report_at_the_end: ObsScriptState, has_unit_stopped: bool
) -> tuple[FakeObsToStop, GivenUpObs, Path]:
    """Return the backend of an OBS the start gave up on and that did not exit, what the start kept of it, and a video.

    Parameters
    ----------
    tmp_path
        Where OBS writes.
    has_noted_its_video
        Whether the report read just after the start closed OBS named this recording's video.
    report_at_the_end
        The report as the end reads it.
    has_unit_stopped
        Whether systemd says duotape's OBS unit has stopped by the end.

    Returns
    -------
    tuple[FakeObsToStop, GivenUpObs, Path]
        The backend, holding the report as the end reads it; what the start kept of OBS; and this recording's video,
        on disk whether or not it was noted.
    """
    video = write_video(tmp_path)
    report_at_close = obs_report(recording=True, last_recording=video if has_noted_its_video else None)
    obs = FakeObsToStop(report=report_at_close, exits=False, has_unit_stopped=has_unit_stopped)
    given_up_obs = close_a_given_up_obs(obs, started_at=STARTED_AT)
    obs.report = report_at_the_end
    return obs, given_up_obs, video


ONE_MINUTE_S = 60
# A report that says OBS stopped, too old to trust: OBS exited later in the meeting, so nothing refreshes it.
STALE_REPORT_OF_A_STOP = obs_report(recording=False, age_s=ONE_MINUTE_S)
FRESH_REPORT_OF_A_RECORDING_BY_HAND = obs_report(recording=True, started_by_duotape=False)
STALE_REPORT_OF_A_RECORDING_BY_HAND = obs_report(recording=True, started_by_duotape=False, age_s=ONE_MINUTE_S)


@pytest.mark.parametrize(
    ("report_at_the_end", "has_unit_stopped", "has_stopped_writing"),
    [
        (STALE_REPORT_OF_A_STOP, True, True),
        (FRESH_REPORT_OF_A_RECORDING_BY_HAND, False, True),
        (STALE_REPORT_OF_A_STOP, False, False),
        (STALE_REPORT_OF_A_RECORDING_BY_HAND, False, False),
        (obs_report(recording=True), False, False),
        (obs_report(recording=False), False, False),
        (None, False, False),
    ],
    ids=[
        "unit-stopped",
        "recording-by-hand",
        "unit-running-report-stale",
        "recording-by-hand-but-stale",
        "recording-for-duotape",
        "stop-confirmed-but-open",
        "no-report",
    ],
)
def test_a_given_up_obs_left_open_stopped_writing_this_recording_only_once_its_unit_stopped_or_one_by_hand_runs(
    tmp_path, report_at_the_end, has_unit_stopped, has_stopped_writing
) -> None:
    # A fresh report of a confirmed stop is not enough here: OBS stays open, and the caller says so.
    obs, _given_up_obs, _video = given_up_obs_left_open(
        tmp_path, has_noted_its_video=True, report_at_the_end=report_at_the_end, has_unit_stopped=has_unit_stopped
    )
    answer = has_the_given_up_obs_stopped_writing_this_recording(obs, report_at_the_end, NOW)
    assert answer is has_stopped_writing


def test_whether_the_unit_of_a_given_up_obs_stopped_is_asked_first(tmp_path) -> None:
    obs, _given_up_obs, _video = given_up_obs_left_open(
        tmp_path,
        has_noted_its_video=True,
        report_at_the_end=FRESH_REPORT_OF_A_RECORDING_BY_HAND,
        has_unit_stopped=True,
    )
    obs.calls.clear()
    assert has_the_given_up_obs_stopped_writing_this_recording(obs, FRESH_REPORT_OF_A_RECORDING_BY_HAND, NOW)
    assert obs.calls == ["unit"]


@pytest.mark.parametrize("has_noted_its_video", [True, False], ids=["noted-its-video", "noted-nothing"])
@pytest.mark.parametrize(
    ("report_at_the_end", "has_unit_stopped"),
    [(STALE_REPORT_OF_A_STOP, True), (FRESH_REPORT_OF_A_RECORDING_BY_HAND, False)],
    ids=["unit-stopped-later", "recording-by-hand-runs"],
)
def test_a_discard_deletes_the_video_of_a_given_up_obs_that_has_stopped_writing_it_and_says_nothing_of_obs(
    tmp_path, has_noted_its_video, report_at_the_end, has_unit_stopped
) -> None:
    _obs, given_up_obs, video = given_up_obs_left_open(
        tmp_path,
        has_noted_its_video=has_noted_its_video,
        report_at_the_end=report_at_the_end,
        has_unit_stopped=has_unit_stopped,
    )
    decision = find_the_video_of_a_given_up_obs(given_up_obs, recordings_dir=tmp_path, now=NOW)
    if has_noted_its_video:
        assert decision == VideoToDiscard(file_to_delete=video)
    else:
        assert decision == VideoToDiscard(problems=(no_video_file_problem(tmp_path),))


@pytest.mark.parametrize("has_noted_its_video", [True, False], ids=["noted-its-video", "noted-nothing"])
def test_a_discard_still_says_a_given_up_obs_whose_unit_runs_may_be_recording(tmp_path, has_noted_its_video) -> None:
    _obs, given_up_obs, video = given_up_obs_left_open(
        tmp_path,
        has_noted_its_video=has_noted_its_video,
        report_at_the_end=STALE_REPORT_OF_A_STOP,
        has_unit_stopped=False,
    )
    decision = find_the_video_of_a_given_up_obs(given_up_obs, recordings_dir=tmp_path, now=NOW)
    if has_noted_its_video:
        assert decision == VideoToDiscard(file_left_unconfirmed=video)
    else:
        expected_problems = (OBS_MAY_BE_RECORDING_PROBLEM, no_video_file_problem(tmp_path))
        assert decision == VideoToDiscard(problems=expected_problems)
