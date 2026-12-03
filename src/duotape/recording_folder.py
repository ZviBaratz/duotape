"""Where one meeting's files go: a private folder per meeting, every file prefixed with the folder's name."""

from __future__ import annotations

import logging
import re
import shutil
from datetime import datetime
from pathlib import Path

from duotape.fs_utils import PRIVATE_DIR_MODE, set_mode_where_supported

LOGGER = logging.getLogger(__name__)
AUDIO_SUFFIX = ".mka"
VIDEO_SUFFIX = ".mp4"
LISTENING_COPY_SUFFIX = "_mixed.opus"
# ffmpeg's warnings and errors, kept in the meeting folder next to the recording.
RECORDER_LOG_NAME = ".ffmpeg.log"

DEFAULT_TITLE_SLUG = "meeting"
MAX_SLUG_LENGTH = 40
FOLDER_TIMESTAMP_FORMAT = "%Y-%m-%d_%H%M"
FOLDER_TIMESTAMP_LENGTH = len("2026-12-02_0936")
MAX_FOLDER_ATTEMPTS = 100
# Anything that is not a letter or digit (in any script, so Hebrew titles survive) becomes a single hyphen.
NON_WORD_RUN_PATTERN = re.compile(r"[\W_]+")


class RecordingFolderError(RuntimeError):
    """Raised when no free folder name is left for a meeting."""


def slugify_title(title: str) -> str:
    """Turn a meeting title into a short, filesystem-safe name.

    Parameters
    ----------
    title
        The title as typed, in any script.

    Returns
    -------
    str
        Lowercase letters and digits joined by single hyphens, at most ``MAX_SLUG_LENGTH`` characters, or
        ``"meeting"`` when nothing usable is left.
    """
    hyphenated = NON_WORD_RUN_PATTERN.sub("-", title.casefold()).strip("-")
    shortened = hyphenated[:MAX_SLUG_LENGTH].strip("-")
    return shortened or DEFAULT_TITLE_SLUG


def create_recording_folder(root: Path, title: str, started_at: datetime) -> Path:
    """Create the private folder for one meeting.

    Parameters
    ----------
    root
        The recordings folder; created if missing.
    title
        The meeting title, slugified into the folder name.
    started_at
        When the meeting recording started; its minute is part of the name.

    Returns
    -------
    Path
        ``<root>/<YYYY-MM-DD_HHMM>_<slug>``, or the same with ``-2``, ``-3`` … when that name is taken. Both it and
        ``root`` are made owner-only where the filesystem allows; on a FAT or exFAT drive they stay as it shows them,
        which the caller checks with ``fs_utils.is_private``.

    Raises
    ------
    RecordingFolderError
        If ``MAX_FOLDER_ATTEMPTS`` names in a row are already taken.
    OSError
        If a folder cannot be created or its permissions cannot be set; no empty meeting folder is left behind.
    """
    root.mkdir(parents=True, exist_ok=True, mode=PRIVATE_DIR_MODE)
    set_mode_where_supported(root, PRIVATE_DIR_MODE)
    base_name = f"{started_at.strftime(FOLDER_TIMESTAMP_FORMAT)}_{slugify_title(title)}"
    for attempt in range(1, MAX_FOLDER_ATTEMPTS + 1):
        folder_name = base_name if attempt == 1 else f"{base_name}-{attempt}"
        folder = root / folder_name
        try:
            folder.mkdir(mode=PRIVATE_DIR_MODE)
        except FileExistsError:
            continue
        try:
            set_mode_where_supported(folder, PRIVATE_DIR_MODE)
        except OSError:
            folder.rmdir()
            raise
        return folder
    raise RecordingFolderError(f"{MAX_FOLDER_ATTEMPTS} folders named {base_name}* already exist in {root}")


def recording_file(folder: Path, suffix: str) -> Path:
    """Return the path of one of a meeting's files, named after its folder.

    Parameters
    ----------
    folder
        The meeting's folder.
    suffix
        The file's suffix, including any qualifier, e.g. ``".mka"`` or ``"_transcript.md"``.

    Returns
    -------
    Path
        ``<folder>/<folder name><suffix>``.
    """
    return folder / f"{folder.name}{suffix}"


def listening_copy_of(recording: Path) -> Path:
    """Return the path of a recording's listening copy: ``<stem>_mixed.opus`` beside it."""
    return recording.with_name(f"{recording.stem}{LISTENING_COPY_SUFFIX}")


def is_listening_copy(path: Path) -> bool:
    """Return whether a file is named like a listening copy."""
    return path.name.endswith(LISTENING_COPY_SUFFIX)


def are_on_one_filesystem(first_path: Path, second_path: Path) -> bool:
    """Return whether two existing paths are on the same filesystem (False when either cannot be examined)."""
    try:
        return first_path.stat().st_dev == second_path.stat().st_dev
    except OSError:
        return False


def move_video_into_meeting_folder(video_file: Path, folder: Path) -> Path | None:
    """Move OBS's video into the meeting folder under the meeting's name.

    Parameters
    ----------
    video_file
        The file OBS recorded, wherever OBS wrote it.
    folder
        The meeting's folder.

    Returns
    -------
    Path or None
        The video's new path, or None when it could not be moved (it is then still at ``video_file``).
    """
    collected_file = recording_file(folder, VIDEO_SUFFIX)
    try:
        shutil.move(video_file, collected_file)
    except OSError as err:
        LOGGER.warning("could not move %s into the meeting folder: %s", video_file, err)
        return None
    return collected_file


def rename_video_into_meeting_folder(video_file: Path, folder: Path) -> Path | None:
    """Rename OBS's video into the meeting folder under the meeting's name, never copying it.

    A rename takes no time. It fails across filesystems, and across two mount points of one filesystem, where a
    move would be a copy as long as the meeting.

    Parameters
    ----------
    video_file
        The file OBS recorded, wherever OBS wrote it.
    folder
        The meeting's folder.

    Returns
    -------
    Path or None
        The video's new path, or None when it could not be renamed (it is then still at ``video_file``).
    """
    collected_file = recording_file(folder, VIDEO_SUFFIX)
    try:
        video_file.rename(collected_file)
    except OSError as err:
        LOGGER.warning("could not rename %s into the meeting folder, so it is left where it is: %s", video_file, err)
        return None
    return collected_file


def folder_started_at(folder: Path) -> datetime | None:
    """Return the start time a meeting folder's name carries, or None when the name does not begin with one.

    Parameters
    ----------
    folder
        A meeting folder, named ``2026-12-02_0936_<title>`` when duotape made it.
    """
    timestamp_text = folder.name[:FOLDER_TIMESTAMP_LENGTH]
    # strptime accepts a short "%H%M" ("09" reads as 00:09), so the length is checked here.
    if len(timestamp_text) < FOLDER_TIMESTAMP_LENGTH:
        return None
    try:
        return datetime.strptime(timestamp_text, FOLDER_TIMESTAMP_FORMAT)
    except ValueError:
        return None
