"""Discarding a recording: the words the user sees, and the deletion of the recording's files by known names.

A discard never deletes anything it was not told is the recording's own: each file is named by the caller or by the
recorder's fixed names in the meeting folder, nothing is found by a pattern, and no folder is ever removed with its
contents.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from duotape.notifications import Urgency
from duotape.package_data import ICON_IDLE, ICON_WARNING
from duotape.recording_folder import AUDIO_SUFFIX, RECORDER_LOG_NAME, recording_file
from duotape.session_state import clock_time_of

LOGGER = logging.getLogger(__name__)

DISCARD_QUESTION_SUMMARY = "Discard this recording?"
KEEP_RECORDING_ACTION = "keep"
DISCARD_ACTION = "discard"
# The question's buttons. The tray menu's "Discard recording…" (``tray_menu.DISCARD_LABEL``) is another string. The
# call-end guard's prompts (``session_notices``) share the keep button's label.
KEEP_RECORDING_LABEL = "Keep recording"
DISCARD_BUTTON_LABEL = "Discard"
# Keep first, and no "default" action: a click on the question's body keeps recording.
DISCARD_QUESTION_ACTIONS = ((KEEP_RECORDING_ACTION, KEEP_RECORDING_LABEL), (DISCARD_ACTION, DISCARD_BUTTON_LABEL))
DISCARDING_STATUS = "Discarding…"
DISCARDING_TOOLTIP = "duotape: discarding…"
DISCARDING_BODY = "Deleting this recording's files."
DISCARDED_SUMMARY = "Recording discarded"
DISCARDED_BODY = "Nothing was saved."
DISCARDED_WITH_PROBLEMS_SUMMARY = "Discarded, with problems"
# The terminal's words for the same two ends, after "duotape: " (``duotape discard`` and ``duotape stop --wait``).
DISCARDED_CLEANLY_MESSAGE = "discarded; nothing was saved"
DISCARDED_WITH_PROBLEMS_MESSAGE = "discarded, with problems"
CRASHED_DISCARD_NOTE = "duotape stopped in the middle of the discard."

LINKED_FOLDER_REASON = "its folder is a link to another place"
MOVED_DURING_RECORDING_REASON = "it was moved or renamed during the recording"
QUESTION_TAIL = "This cannot be undone."
# What the question says will be deleted.
AUDIO_AND_VIDEO_CONTENTS = "the audio and the screen video"
AUDIO_ONLY_CONTENTS = "the audio"

# The supervisor's answers to a discard asked for over D-Bus (``duotape discard``).
DISCARDING_ANSWER = "discarding"
# A stop that keeps the recording has begun, so it is being saved.
TOO_LATE_ANSWER = "too-late"
# The recording the asker confirmed is not this one: it ended, and another began.
NOT_THAT_RECORDING_ANSWER = "not-that-recording"


@dataclass(frozen=True)
class DiscardOutcome:
    """What a discard left behind.

    Attributes
    ----------
    left_behind
        One sentence per item that was not deleted, in the words the user is shown; empty when all is gone.
    """

    left_behind: tuple[str, ...]

    @property
    def is_clean(self) -> bool:
        """Whether nothing was left behind."""
        return not self.left_behind


@dataclass(frozen=True)
class DiscardEndNotice:
    """The last notification of a discard.

    Attributes
    ----------
    summary, body
        "Recording discarded" and "Nothing was saved.", or "Discarded, with problems" and one line per item left.
    urgency
        Critical when something was left, so that the notice stays on screen.
    icon
        The idle icon when everything is gone, the warning icon otherwise.
    """

    summary: str
    body: str
    urgency: Urgency
    icon: str


def discard_end_notice(items_left: Sequence[str]) -> DiscardEndNotice:
    """Return how the end of a discard is announced, given what it left behind.

    Parameters
    ----------
    items_left
        One sentence per item left behind, most urgent first; empty when everything was deleted.

    Returns
    -------
    DiscardEndNotice
        "Recording discarded" only when nothing was left.
    """
    if not items_left:
        return DiscardEndNotice(DISCARDED_SUMMARY, DISCARDED_BODY, Urgency.NORMAL, ICON_IDLE)
    items_left_lines = "\n".join(items_left)
    return DiscardEndNotice(DISCARDED_WITH_PROBLEMS_SUMMARY, items_left_lines, Urgency.CRITICAL, ICON_WARNING)


def discard_question_body(started_at: str, has_video: bool) -> str:
    """Return what the discard question says will be deleted.

    Parameters
    ----------
    started_at
        The recording's ISO start time, as the status holds it.
    has_video
        Whether the recording has a screen video.

    Returns
    -------
    str
        For example "Everything recorded since 09:36 will be deleted: the audio. This cannot be undone." The time is
        left out when ``started_at`` cannot be read.
    """
    clock_time = clock_time_of(started_at)
    since = f" since {clock_time}" if clock_time else ""
    contents = AUDIO_AND_VIDEO_CONTENTS if has_video else AUDIO_ONLY_CONTENTS
    return f"Everything recorded{since} will be deleted: {contents}. {QUESTION_TAIL}"


def delete_recording_files(
    folder: Path | None,
    video_file: Path | None,
    *,
    video_left_unconfirmed: Path | None,
    level_files: Sequence[Path],
) -> DiscardOutcome:
    """Delete a recording's own files, by exact name, and its folder when nothing else is in it.

    The recording's own files are the audio track and the recorder's log in ``folder`` (named as the recorder names
    them), ``video_file`` wherever OBS wrote it (deleted there, never moved), and ``level_files``. Nothing is found
    by pattern, no subfolder is entered, and the folder is removed only when it is empty.

    Parameters
    ----------
    folder
        The meeting folder, or None when none was made.
    video_file
        OBS's video, when OBS confirmed it stopped; None when there is none to delete.
    video_left_unconfirmed
        OBS's video when OBS did not confirm it stopped. It is not deleted (OBS may be writing it); the outcome names
        it so the user can close OBS and delete it.
    level_files
        The level-meter files of this recording.

    Returns
    -------
    DiscardOutcome
        The sentence for every item left behind.
    """
    # A meeting folder that is itself a link would send the deletions to wherever it points, so nothing is deleted
    # inside it; the recording's own files still there are named as left behind.
    is_folder_linked = folder is not None and folder.is_symlink()
    known_files: list[Path] = []
    if folder is not None and not is_folder_linked:
        known_files += [recording_file(folder, AUDIO_SUFFIX), folder / RECORDER_LOG_NAME]
    if video_file is not None:
        known_files.append(video_file)
    known_files += level_files

    left_behind: list[str] = []
    if video_left_unconfirmed is not None:
        # First: it is the most urgent, and the stop path puts the same warning first.
        left_behind.append(f"OBS may still be recording. Close it, then delete {video_left_unconfirmed}.")
    undeleted_files: set[Path] = set()
    for known_file in known_files:
        failure_reason = _delete_one_file(known_file)
        if failure_reason is not None:
            undeleted_files.add(known_file)
            left_behind.append(_could_not_delete_sentence(known_file, failure_reason))
    if folder is not None:
        if is_folder_linked:
            left_behind += _files_left_behind_a_linked_folder(folder)
        else:
            left_behind += _remove_folder_if_empty(folder, undeleted_files)
    return DiscardOutcome(left_behind=tuple(left_behind))


def items_moved_during_the_recording(folder: Path) -> list[str]:
    """Name the meeting folder, or else its audio, when it is no longer where the recorder began writing it.

    ffmpeg writes through the file it opened at the start, so a folder or audio file moved or renamed while it
    recorded holds the audio at a path that a deletion by known names never reaches. Without this, that deletion would
    find nothing at the old paths and call the discard clean. Call it before the deletion, which also leaves nothing
    at those paths.

    Parameters
    ----------
    folder
        The meeting folder the recorder was started in.

    Returns
    -------
    list[str]
        "Could not delete <folder>: it was moved or renamed during the recording." when the folder is gone; the same
        sentence for the audio file when only that is gone; empty when both are where the recorder put them.
    """
    if not folder.exists():
        return [_could_not_delete_sentence(folder, MOVED_DURING_RECORDING_REASON)]
    audio_file = recording_file(folder, AUDIO_SUFFIX)
    if not audio_file.exists():
        return [_could_not_delete_sentence(audio_file, MOVED_DURING_RECORDING_REASON)]
    return []


def _files_left_behind_a_linked_folder(folder: Path) -> list[str]:
    """Name the recording's own files that exist behind a linked meeting folder; nothing in it is deleted or listed."""
    own_files = (recording_file(folder, AUDIO_SUFFIX), folder / RECORDER_LOG_NAME)
    return [_could_not_delete_sentence(own_file, LINKED_FOLDER_REASON) for own_file in own_files if own_file.exists()]


def _delete_one_file(path: Path) -> str | None:
    """Delete one file; return why it could not be deleted, or None when it is gone (or never was there)."""
    try:
        path.unlink(missing_ok=True)
    except OSError as err:
        LOGGER.warning("could not delete %s: %s", path, err)
        return _reason_of(err)
    return None


def _reason_of(error: OSError) -> str:
    """Return the system's words for why an operation failed, or the error's text when it gave none."""
    return error.strerror or str(error)


def _could_not_delete_sentence(path: Path, reason: str) -> str:
    """Return the sentence that names a file or folder that was not deleted, and why."""
    return f"Could not delete {path}: {reason}."


def _other_files_kept_sentence(folder: Path) -> str:
    """Return the sentence that says the folder's remaining files were kept."""
    return f"Your other files in {folder} were kept."


def _remove_folder_if_empty(folder: Path, undeleted_files: set[Path]) -> list[str]:
    """Remove the folder if nothing is in it; return the sentences for what keeps it or stops its removal."""
    try:
        remaining_entries = set(folder.iterdir())
    except FileNotFoundError:
        return []
    except OSError as err:
        LOGGER.warning("could not list %s: %s", folder, err)
        return [_could_not_delete_sentence(folder, _reason_of(err))]
    if remaining_entries - undeleted_files:
        return [_other_files_kept_sentence(folder)]
    if undeleted_files:
        return []  # the folder stays because of the files already named
    try:
        folder.rmdir()
    except OSError as err:
        LOGGER.warning("could not remove %s: %s", folder, err)
        return [_could_not_delete_sentence(folder, _reason_of(err))]
    return []
