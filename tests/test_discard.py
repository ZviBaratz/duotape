"""The discard's deletion by known names, and its words."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from duotape.discard import (
    CRASHED_DISCARD_NOTE,
    DISCARD_ACTION,
    DISCARD_BUTTON_LABEL,
    DISCARD_QUESTION_ACTIONS,
    DISCARD_QUESTION_SUMMARY,
    DISCARDED_BODY,
    DISCARDED_CLEANLY_MESSAGE,
    DISCARDED_SUMMARY,
    DISCARDED_WITH_PROBLEMS_MESSAGE,
    DISCARDED_WITH_PROBLEMS_SUMMARY,
    DISCARDING_ANSWER,
    DISCARDING_BODY,
    DISCARDING_STATUS,
    DISCARDING_TOOLTIP,
    KEEP_RECORDING_ACTION,
    KEEP_RECORDING_LABEL,
    LINKED_FOLDER_REASON,
    MOVED_DURING_RECORDING_REASON,
    NOT_THAT_RECORDING_ANSWER,
    TOO_LATE_ANSWER,
    DiscardOutcome,
    delete_recording_files,
    discard_end_notice,
    discard_question_body,
    items_moved_during_the_recording,
)
from duotape.notifications import Urgency
from duotape.package_data import ICON_IDLE, ICON_WARNING
from duotape.recording_folder import AUDIO_SUFFIX, VIDEO_SUFFIX, recording_file
from duotape.session_state import clock_time_of

IS_ROOT = hasattr(os, "geteuid") and os.geteuid() == 0


def make_meeting(tmp_path: Path) -> tuple[Path, Path, list[Path]]:
    """Return a meeting folder holding its audio track and log, the video in another folder, and two level files."""
    folder = tmp_path / "recordings" / "2026-12-02_0936_standup"
    folder.mkdir(parents=True)
    recording_file(folder, AUDIO_SUFFIX).write_bytes(b"audio")
    (folder / ".ffmpeg.log").write_text("log")
    obs_folder = tmp_path / "obs"
    obs_folder.mkdir()
    video_file = obs_folder / "obs-video.mp4"
    video_file.write_bytes(b"video")
    level_files = []
    for name in ("them.levels", "me.levels"):
        level_file = tmp_path / name
        level_file.write_text("-20")
        level_files.append(level_file)
    return folder, video_file, level_files


def test_a_discard_deletes_the_recordings_own_files_and_the_empty_folder(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)

    outcome = delete_recording_files(folder, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert outcome.is_clean
    assert outcome.left_behind == ()
    assert not folder.exists()
    assert not video_file.exists()
    assert not any(level_file.exists() for level_file in level_files)


def test_a_discard_keeps_other_files_and_says_so(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)
    (folder / "notes.txt").write_text("mine")

    outcome = delete_recording_files(folder, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert (folder / "notes.txt").read_text() == "mine"
    assert not recording_file(folder, AUDIO_SUFFIX).exists()
    assert not (folder / ".ffmpeg.log").exists()
    assert outcome.left_behind == (f"Your other files in {folder} were kept.",)
    assert not outcome.is_clean


def test_a_discard_deletes_the_video_where_obs_wrote_it(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)
    (folder / "notes.txt").write_text("mine")  # keeps the folder, so the next check looks at something real

    delete_recording_files(folder, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert not video_file.exists()
    assert video_file.parent.is_dir()
    assert not recording_file(folder, VIDEO_SUFFIX).exists()


def test_a_discard_without_a_folder_still_deletes_the_video_and_levels(tmp_path):
    _, video_file, level_files = make_meeting(tmp_path)

    outcome = delete_recording_files(None, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert outcome.is_clean
    assert not video_file.exists()


@pytest.mark.skipif(IS_ROOT, reason="permissions do not stop root from deleting")
def test_a_file_that_cannot_be_deleted_is_named(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)
    track = recording_file(folder, AUDIO_SUFFIX)
    folder.chmod(0o500)
    try:
        outcome = delete_recording_files(folder, video_file, video_left_unconfirmed=None, level_files=level_files)
    finally:
        folder.chmod(0o700)

    assert track.exists()
    assert any(item.startswith(f"Could not delete {track}: ") for item in outcome.left_behind)
    assert not outcome.is_clean


def test_a_known_name_that_is_a_folder_is_named_and_not_entered(tmp_path):
    # Works as root too: unlinking a directory fails whoever asks.
    folder, video_file, level_files = make_meeting(tmp_path)
    log_path = folder / ".ffmpeg.log"
    log_path.unlink()
    log_path.mkdir()
    (log_path / "inner.txt").write_text("keep")

    outcome = delete_recording_files(folder, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert (log_path / "inner.txt").exists()
    assert any(item.startswith(f"Could not delete {log_path}: ") for item in outcome.left_behind)
    assert not any(item.startswith("Your other files") for item in outcome.left_behind)


def test_an_unconfirmed_obs_stop_names_the_video_and_keeps_it(tmp_path):
    folder, _, level_files = make_meeting(tmp_path)
    video_file = tmp_path / "obs" / "obs-video.mp4"

    outcome = delete_recording_files(folder, None, video_left_unconfirmed=video_file, level_files=level_files)

    assert video_file.exists()
    assert outcome.left_behind == (f"OBS may still be recording. Close it, then delete {video_file}.",)


def test_a_discard_never_removes_a_folder_recursively(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)
    subfolder = folder / "extras"
    subfolder.mkdir()
    (subfolder / "deep.txt").write_text("keep")

    outcome = delete_recording_files(folder, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert (subfolder / "deep.txt").read_text() == "keep"
    assert outcome.left_behind == (f"Your other files in {folder} were kept.",)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="no symlinks")
def test_a_meeting_folder_that_is_a_link_is_not_deleted_through(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)
    link = tmp_path / "recordings" / "linked_meeting"
    link.symlink_to(folder, target_is_directory=True)
    recording_file(link, AUDIO_SUFFIX).write_bytes(b"other audio")  # <target>/<link name>.mka
    (link / ".ffmpeg.log").write_text("other log")

    outcome = delete_recording_files(link, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert recording_file(link, AUDIO_SUFFIX).read_bytes() == b"other audio"
    assert (folder / ".ffmpeg.log").read_text() == "other log"
    assert link.is_symlink()
    reason = LINKED_FOLDER_REASON
    assert outcome.left_behind == (
        f"Could not delete {recording_file(link, AUDIO_SUFFIX)}: {reason}.",
        f"Could not delete {link / '.ffmpeg.log'}: {reason}.",
    )
    assert not any("were kept" in sentence for sentence in outcome.left_behind)
    assert not video_file.exists()


def test_a_linked_meeting_folder_without_the_recordings_files_says_nothing_about_it(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)
    for leftover in folder.iterdir():
        leftover.unlink()
    link = tmp_path / "recordings" / "linked_meeting"
    link.symlink_to(folder, target_is_directory=True)

    outcome = delete_recording_files(link, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert outcome.is_clean
    assert link.is_symlink()


def test_the_obs_warning_comes_before_the_files_that_could_not_be_deleted(tmp_path):
    folder, _, level_files = make_meeting(tmp_path)
    log_path = folder / ".ffmpeg.log"
    log_path.unlink()
    log_path.mkdir()
    video_file = tmp_path / "obs" / "obs-video.mp4"

    outcome = delete_recording_files(folder, None, video_left_unconfirmed=video_file, level_files=level_files)

    assert outcome.left_behind[0] == f"OBS may still be recording. Close it, then delete {video_file}."
    assert outcome.left_behind[1].startswith(f"Could not delete {log_path}: ")


def test_a_missing_file_is_not_a_problem(tmp_path):
    folder, video_file, level_files = make_meeting(tmp_path)
    video_file.unlink()
    level_files[0].unlink()

    outcome = delete_recording_files(folder, video_file, video_left_unconfirmed=None, level_files=level_files)

    assert outcome.is_clean


def test_a_meeting_folder_that_is_gone_was_moved_during_the_recording(tmp_path):
    folder, _video_file, _level_files = make_meeting(tmp_path)
    folder.rename(folder.with_name("renamed"))

    assert items_moved_during_the_recording(folder) == [
        f"Could not delete {folder}: it was moved or renamed during the recording."
    ]


def test_an_audio_file_that_is_gone_was_moved_during_the_recording(tmp_path):
    folder, _video_file, _level_files = make_meeting(tmp_path)
    audio_file = recording_file(folder, AUDIO_SUFFIX)
    audio_file.unlink()

    assert items_moved_during_the_recording(folder) == [
        f"Could not delete {audio_file}: it was moved or renamed during the recording."
    ]


def test_a_recording_where_the_recorder_put_it_was_not_moved(tmp_path):
    folder, _video_file, _level_files = make_meeting(tmp_path)

    assert items_moved_during_the_recording(folder) == []


def test_the_question_names_the_video_only_when_there_is_one():
    with_video = discard_question_body("2026-12-02T09:36:00", has_video=True)
    audio_only = discard_question_body("2026-12-02T09:36:00", has_video=False)

    assert with_video == (
        "Everything recorded since 09:36 will be deleted: the audio and the screen video. This cannot be undone."
    )
    assert audio_only == "Everything recorded since 09:36 will be deleted: the audio. This cannot be undone."


def test_the_question_still_reads_when_the_start_time_does_not():
    assert discard_question_body("garbage", has_video=False) == (
        "Everything recorded will be deleted: the audio. This cannot be undone."
    )


def test_a_discard_that_left_nothing_ends_on_recording_discarded():
    end_notice = discard_end_notice([])
    assert (end_notice.summary, end_notice.body) == ("Recording discarded", "Nothing was saved.")
    assert (end_notice.urgency, end_notice.icon) == (Urgency.NORMAL, ICON_IDLE)


def test_a_discard_that_left_something_names_each_item_on_its_own_line():
    items_left = ["OBS may still be recording. Close it now.", "Your other files in /r/m were kept."]
    end_notice = discard_end_notice(items_left)
    assert (end_notice.summary, end_notice.body.splitlines()) == ("Discarded, with problems", items_left)
    assert (end_notice.urgency, end_notice.icon) == (Urgency.CRITICAL, ICON_WARNING)


def test_the_outcome_is_clean_only_with_nothing_left():
    assert DiscardOutcome(left_behind=()).is_clean
    assert not DiscardOutcome(left_behind=("x",)).is_clean


def test_the_words_are_the_copy_tables():
    assert DISCARD_QUESTION_SUMMARY == "Discard this recording?"
    assert KEEP_RECORDING_ACTION == "keep"
    assert DISCARD_ACTION == "discard"
    assert (KEEP_RECORDING_LABEL, DISCARD_BUTTON_LABEL) == ("Keep recording", "Discard")
    assert DISCARD_QUESTION_ACTIONS == (("keep", "Keep recording"), ("discard", "Discard"))
    assert CRASHED_DISCARD_NOTE == "duotape stopped in the middle of the discard."
    assert DISCARDING_STATUS == "Discarding…"
    assert DISCARDING_TOOLTIP == "duotape: discarding…"
    assert DISCARDING_BODY == "Deleting this recording's files."
    assert DISCARDED_SUMMARY == "Recording discarded"
    assert DISCARDED_BODY == "Nothing was saved."
    assert DISCARDED_WITH_PROBLEMS_SUMMARY == "Discarded, with problems"
    assert MOVED_DURING_RECORDING_REASON == "it was moved or renamed during the recording"
    assert DISCARDED_CLEANLY_MESSAGE == "discarded; nothing was saved"
    assert DISCARDED_WITH_PROBLEMS_MESSAGE == "discarded, with problems"


def test_the_discard_answers_are_the_words_duotape_discard_reads():
    # `duotape discard` (another process) compares the supervisor's answer with these words.
    assert (DISCARDING_ANSWER, TOO_LATE_ANSWER, NOT_THAT_RECORDING_ANSWER) == (
        "discarding",
        "too-late",
        "not-that-recording",
    )


def test_clock_time_of_reads_the_status_format():
    assert clock_time_of("2026-12-02T09:36:41") == "09:36"
    assert clock_time_of("not a time") is None
    assert clock_time_of("") is None
