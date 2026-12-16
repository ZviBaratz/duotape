"""The meeting folders: the recent ones the tray lists, the files each has, and each one's label; and all of them.

Only the recordings folder's top level is read. A meeting is a real folder (never a link) whose name begins with
duotape's start timestamp, and that is valid UTF-8 as every name duotape makes is; anything else there, such as
the user's own notes, is ignored. A meeting's files are noted
only when they are regular files, never links, so nothing outside the meeting folder is reached through one.
"""

from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from duotape.recording_folder import (
    DEFAULT_TITLE_SLUG,
    FOLDER_TIMESTAMP_LENGTH,
    LISTENING_COPY_SUFFIX,
    VIDEO_SUFFIX,
    folder_started_at,
    recording_file,
)
from duotape.transcript_text import TRANSCRIPT_SUFFIX

RECENT_MEETINGS_LIMIT = 10
# The character between a meeting folder's timestamp and its title slug.
TITLE_SLUG_SEPARATOR = "_"
SLUG_WORD_SEPARATOR = "-"
# The "-2", "-3" … that create_recording_folder adds when a meeting's name is taken.
CLASH_SUFFIX_PATTERN = re.compile(r"^(?P<base>.+)-(?P<number>\d+)$")
LABEL_TITLE_SEPARATOR = " · "
# English names whatever the locale, like the rest of duotape's text (strftime's %a and %b follow LC_TIME).
WEEKDAY_NAMES = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
MONTH_NAMES = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


@dataclass(frozen=True)
class RecentMeeting:
    """One meeting folder and the files in it that can be opened (None when a file is not there)."""

    folder: Path
    started_at: datetime
    title: str | None
    listening_copy: Path | None
    video: Path | None
    transcript: Path | None


def list_recent_meetings(recordings_dir: Path, limit: int = RECENT_MEETINGS_LIMIT) -> list[RecentMeeting]:
    """Return the newest meetings in ``recordings_dir``, newest first.

    Parameters
    ----------
    recordings_dir
        The recordings folder; it may itself be a link (a folder moved to another disk), as everywhere in duotape.
    limit
        How many meetings to return at most.

    Returns
    -------
    list[RecentMeeting]
        Ordered by start time, newest first; meetings that started in the same minute follow their folder names, so
        a ``-2`` comes after its base. Empty when ``recordings_dir`` does not exist yet.

    Raises
    ------
    OSError
        If ``recordings_dir`` exists but cannot be listed, e.g. ``NotADirectoryError`` for a file in its place or
        ``PermissionError``. A meeting file that cannot be looked at counts as absent instead.
    """
    meeting_starts = _meeting_folder_starts_newest_first(recordings_dir)
    folder_names = {name for name, _started_at in meeting_starts}
    return [
        _recent_meeting(recordings_dir / name, started_at, folder_names) for name, started_at in meeting_starts[:limit]
    ]


def list_meeting_folders(recordings_dir: Path) -> list[Path]:
    """Return every meeting folder in ``recordings_dir``, newest first, by the rules of ``list_recent_meetings``.

    Parameters
    ----------
    recordings_dir
        The recordings folder; it may itself be a link.

    Returns
    -------
    list[Path]
        Every meeting folder, in the order ``list_recent_meetings`` lists them, without its limit. Empty when
        ``recordings_dir`` does not exist yet.

    Raises
    ------
    OSError
        If ``recordings_dir`` exists but cannot be listed, e.g. ``NotADirectoryError`` or ``PermissionError``.
    """
    return [recordings_dir / name for name, _started_at in _meeting_folder_starts_newest_first(recordings_dir)]


def _meeting_folder_starts_newest_first(recordings_dir: Path) -> list[tuple[str, datetime]]:
    """Return each meeting folder's name and start time, newest first; empty when ``recordings_dir`` does not exist.

    Meetings that started in the same minute follow their folder names, so a ``-2`` comes after its base.

    Parameters
    ----------
    recordings_dir
        The recordings folder.

    Raises
    ------
    OSError
        If ``recordings_dir`` exists but cannot be listed.
    """
    try:
        meeting_starts = _meeting_folder_starts(recordings_dir)
    except FileNotFoundError:
        return []
    by_name = sorted(meeting_starts.items())
    return sorted(by_name, key=lambda name_and_start: name_and_start[1], reverse=True)


def _meeting_folder_starts(recordings_dir: Path) -> dict[str, datetime]:
    """Return the start time of each meeting folder in ``recordings_dir``, by folder name; raise ``OSError``."""
    meeting_starts: dict[str, datetime] = {}
    with os.scandir(recordings_dir) as entries:
        for entry in entries:
            if not _is_real_folder(entry) or not _is_utf8_name(entry.name):
                continue
            started_at = folder_started_at(Path(entry.name))
            if started_at is not None and _has_title_slug_or_none(entry.name):
                meeting_starts[entry.name] = started_at
    return meeting_starts


def _is_real_folder(entry: os.DirEntry[str]) -> bool:
    """Return whether ``entry`` is a folder and not a link; one that cannot be looked at is not."""
    try:
        return entry.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _is_utf8_name(name: str) -> bool:
    """Return whether ``name`` is valid UTF-8 on disk.

    A name that is not (one copied from an old Latin-1 drive) reads back with lone surrogates, which D-Bus cannot
    send: as a label it would leave every request for the tray's menu unanswered.
    """
    try:
        name.encode()
    except UnicodeEncodeError:
        return False
    return True


def _has_title_slug_or_none(folder_name: str) -> bool:
    """Return whether the name ends at its timestamp or goes on with the separator, as duotape names folders."""
    rest = folder_name[FOLDER_TIMESTAMP_LENGTH:]
    return not rest or rest.startswith(TITLE_SLUG_SEPARATOR)


def _recent_meeting(folder: Path, started_at: datetime, folder_names: set[str]) -> RecentMeeting:
    """Return the meeting in ``folder``, with the files it has and the title its name carries."""
    return RecentMeeting(
        folder=folder,
        started_at=started_at,
        title=_title_of(folder.name, folder_names),
        listening_copy=_regular_file_or_none(recording_file(folder, LISTENING_COPY_SUFFIX)),
        video=_regular_file_or_none(recording_file(folder, VIDEO_SUFFIX)),
        transcript=_regular_file_or_none(recording_file(folder, TRANSCRIPT_SUFFIX)),
    )


def _regular_file_or_none(file: Path) -> Path | None:
    """Return ``file`` when it is a regular file, not a link; None when it is anything else or cannot be looked at."""
    try:
        file_mode = file.lstat().st_mode
    except OSError:
        return None
    return file if stat.S_ISREG(file_mode) else None


def _title_of(folder_name: str, folder_names: set[str]) -> str | None:
    """Return the title a meeting folder's name carries, or None for an untitled meeting.

    Parameters
    ----------
    folder_name
        ``<timestamp>_<slug>``, with ``-2``, ``-3`` … when the name was taken.
    folder_names
        Every meeting folder's name in the same folder: a ``-<n>`` is dropped only when the name without it is among
        them, so a title that itself ends in a number ("sprint-2") keeps it.

    Returns
    -------
    str | None
        The slug with its hyphens shown as spaces; None when it is the default "meeting" or there is none.
    """
    slug = folder_name[FOLDER_TIMESTAMP_LENGTH + len(TITLE_SLUG_SEPARATOR) :]
    clash = CLASH_SUFFIX_PATTERN.match(slug)
    if clash is not None and folder_name.removesuffix(f"-{clash['number']}") in folder_names:
        slug = clash["base"]
    if not slug or slug == DEFAULT_TITLE_SLUG:
        return None
    return slug.replace(SLUG_WORD_SEPARATOR, " ")


def meeting_label(meeting: RecentMeeting, today: date) -> str:
    """Return the menu label of ``meeting``, e.g. "Wed 2 Dec, 09:36 · weekly sync".

    Parameters
    ----------
    meeting
        The meeting to name. Its title, when it has one, follows the start time; this is the one place a label is
        built, so a title kept elsewhere can later replace the folder's.
    today
        The current date: the year is shown only for a meeting from another year.

    Returns
    -------
    str
        The weekday, the day, the month (and the year when not this year), then the start time.
    """
    started_at = meeting.started_at
    weekday = WEEKDAY_NAMES[started_at.weekday()]
    month = MONTH_NAMES[started_at.month - 1]
    year_part = "" if started_at.year == today.year else f" {started_at.year}"
    start_time = f"{started_at.hour:02d}:{started_at.minute:02d}"
    label = f"{weekday} {started_at.day} {month}{year_part}, {start_time}"
    if meeting.title is None:
        return label
    return f"{label}{LABEL_TITLE_SEPARATOR}{meeting.title}"
