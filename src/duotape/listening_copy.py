"""The listening copy: a small mono Opus file mixing both tracks, so any player can play the meeting.

A ``.mka`` with two tracks plays only one of them in most players. ffmpeg reads the recording and writes the copy
through inherited file descriptors, so no argument names the meeting (see ``media_descriptors``).
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
from collections.abc import Callable, Generator
from contextlib import ExitStack, contextmanager
from pathlib import Path

from duotape.media_descriptors import (
    create_for_writing,
    descriptor_input_arguments,
    descriptor_url_arguments,
    open_for_reading,
)
from duotape.preflight import MIN_FREE_SPACE_AUDIO_GB, free_space_gb
from duotape.recording_folder import listening_copy_of
from duotape.transcription import GAP_PRESERVING_RESAMPLE

LOGGER = logging.getLogger(__name__)
LISTENING_COPY_BITRATE = "64k"
MIN_FREE_SPACE_FOR_COPY_GB = MIN_FREE_SPACE_AUDIO_GB
# The longest summary of ffmpeg's errors a notification is given; one line of ffmpeg's can be long.
MAX_STDERR_SUMMARY_CHARS = 300
STDERR_LINE_SEPARATOR = "; "
TRUNCATION_MARK = "…"
NOTHING_WRITTEN_PROBLEM = "ffmpeg wrote nothing"
# The context ffmpeg puts before a line: the component and its address, as in "[aost#0:0 @ 0x55cf6a7daa80] ".
FFMPEG_CONTEXT_PREFIX_PATTERN = re.compile(r"^\[[^\]]* @ 0x[0-9a-f]+\]\s*")
# Any run of non-space characters holding a slash: a path, or a URL, which the user must not be shown.
PATH_LIKE_PATTERN = re.compile(r"\S*/\S*")
PATH_PLACEHOLDER = "<file>"
THEM_TRACK_FILTER = f"[0:a:0]{GAP_PRESERVING_RESAMPLE}[them]"
ME_TRACK_FILTER = f"[0:a:1]{GAP_PRESERVING_RESAMPLE}[me]"
MIX_FILTER = "[them][me]amix=inputs=2:duration=longest:normalize=0[mix]"
# An OSError made without an errno (by Python code, not the kernel) has no strerror to show.
UNKNOWN_OS_ERROR_REASON = "unknown error"
MEETING_FOLDER_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC

RunCommand = Callable[..., subprocess.CompletedProcess[str]]


class ListeningCopyError(RuntimeError):
    """Raised when the listening copy cannot be made. The message is shown to the user, and names no path."""


def build_mix_command(input_descriptor: int, output_descriptor: int) -> list[str]:
    """Return the ffmpeg command that mixes track 0 (the other side) and track 1 (you) into mono Opus.

    The recording is read from ``input_descriptor`` and the copy written to ``output_descriptor``. Each track is
    resampled with its gaps kept, so a track that starts late keeps its offset in the mix.
    """
    mix_graph = ";".join((THEM_TRACK_FILTER, ME_TRACK_FILTER, MIX_FILTER))
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error",
        *descriptor_input_arguments(input_descriptor),
        "-filter_complex", mix_graph,
        "-map", "[mix]", "-ac", "1", "-c:a", "libopus", "-b:a", LISTENING_COPY_BITRATE, "-f", "ogg",
        *descriptor_url_arguments(output_descriptor),
    ]  # fmt: skip


def _shown_stderr_line(line: str) -> str:
    """Return one line of ffmpeg's stderr as the user is shown it: without ffmpeg's context prefix or any path."""
    line_without_context = FFMPEG_CONTEXT_PREFIX_PATTERN.sub("", line.strip())
    return PATH_LIKE_PATTERN.sub(PATH_PLACEHOLDER, line_without_context)


def _summarize_ffmpeg_errors(stderr: str | None) -> str:
    """Return ffmpeg's first and last error lines, made fit for a notification.

    The first line usually names the cause ("Unknown encoder 'libopus'"), and the last what failed in the end. Each
    loses ffmpeg's context prefix and anything path-like, one line is not given twice, and the summary is cut to
    ``MAX_STDERR_SUMMARY_CHARS``.

    Parameters
    ----------
    stderr
        ffmpeg's error output; None when it was not captured.

    Returns
    -------
    str
        The summary; empty when ffmpeg printed nothing.
    """
    shown_lines = [shown_line for shown_line in map(_shown_stderr_line, (stderr or "").splitlines()) if shown_line]
    if not shown_lines:
        return ""
    # A dict keeps the order and drops a repeat: a single line is both the first and the last.
    first_and_last_lines = dict.fromkeys((shown_lines[0], shown_lines[-1]))
    summary = STDERR_LINE_SEPARATOR.join(first_and_last_lines)
    if len(summary) <= MAX_STDERR_SUMMARY_CHARS:
        return summary
    return summary[: MAX_STDERR_SUMMARY_CHARS - len(TRUNCATION_MARK)] + TRUNCATION_MARK


def _os_error_reason(err: OSError) -> str:
    """Return why an operating-system call failed, without the file it names: the text after its errno.

    Parameters
    ----------
    err
        The error; an ``OSError`` made without an errno has no ``strerror``.

    Returns
    -------
    str
        Its ``strerror``, or ``UNKNOWN_OS_ERROR_REASON``.
    """
    return err.strerror or UNKNOWN_OS_ERROR_REASON


@contextmanager
def _open_meeting_folder(folder: Path) -> Generator[int]:
    """Open the recording's folder, for the files inside it to be found through it even if it is renamed.

    Raises
    ------
    ListeningCopyError
        If the folder cannot be opened.
    """
    try:
        folder_descriptor = os.open(folder, MEETING_FOLDER_OPEN_FLAGS)
    except OSError as err:
        # The reason only: the error's own text names the recording's folder.
        raise ListeningCopyError(f"the recording's folder could not be opened: {_os_error_reason(err)}") from err
    try:
        yield folder_descriptor
    finally:
        os.close(folder_descriptor)


def _run_ffmpeg(input_descriptor: int, output_descriptor: int, run: RunCommand) -> None:
    """Run the mix from one inherited descriptor to the other, raising ``ListeningCopyError`` when ffmpeg fails."""
    mix_command = build_mix_command(input_descriptor, output_descriptor)
    try:
        run(mix_command, capture_output=True, text=True, check=True, pass_fds=(input_descriptor, output_descriptor))
    except subprocess.CalledProcessError as err:
        stderr_summary = _summarize_ffmpeg_errors(err.stderr) or f"ffmpeg exited with status {err.returncode}"
        raise ListeningCopyError(f"ffmpeg could not mix the recording: {stderr_summary}") from err
    except OSError as err:
        raise ListeningCopyError(f"ffmpeg could not be run: {_os_error_reason(err)}") from err


def _check_that_ffmpeg_wrote_the_copy(output_descriptor: int) -> None:
    """Refuse an empty copy, so a run that wrote nothing never replaces an earlier copy."""
    try:
        written_bytes = os.fstat(output_descriptor).st_size
    except OSError as err:
        raise ListeningCopyError(f"the listening copy could not be checked: {_os_error_reason(err)}") from err
    if written_bytes == 0:
        raise ListeningCopyError(NOTHING_WRITTEN_PROBLEM)


def _encode_into(part_name: str, recording_name: str, folder_descriptor: int, run: RunCommand) -> None:
    """Mix the recording into the part file, both named inside the open meeting folder.

    Raises
    ------
    ListeningCopyError
        If the recording cannot be read, the part file cannot be created, or ffmpeg fails or writes nothing.
    """
    with ExitStack() as open_descriptors:
        try:
            input_descriptor = open_descriptors.enter_context(
                open_for_reading(recording_name, dir_fd=folder_descriptor)
            )
        except OSError as err:
            raise ListeningCopyError(f"the recording could not be read: {_os_error_reason(err)}") from err
        try:
            output_descriptor = open_descriptors.enter_context(create_for_writing(part_name, dir_fd=folder_descriptor))
        except OSError as err:
            raise ListeningCopyError(f"the listening copy could not be created: {_os_error_reason(err)}") from err
        _run_ffmpeg(input_descriptor, output_descriptor, run)
        _check_that_ffmpeg_wrote_the_copy(output_descriptor)


def _move_into_place(part_name: str, copy_name: str, folder_descriptor: int) -> None:
    """Rename the finished part file to the copy's name, replacing an earlier copy in one step."""
    try:
        os.replace(part_name, copy_name, src_dir_fd=folder_descriptor, dst_dir_fd=folder_descriptor)
    except OSError as err:
        raise ListeningCopyError(f"the listening copy could not be put in place: {_os_error_reason(err)}") from err


def _delete_part_file(part_name: str, folder_descriptor: int) -> None:
    """Delete the part file if there is one. A failure is logged, so it never hides the error that led here."""
    try:
        os.unlink(part_name, dir_fd=folder_descriptor)
    except FileNotFoundError:
        return
    except OSError as err:
        LOGGER.warning("the listening copy's part file could not be deleted: %s", _os_error_reason(err))


def write_listening_copy(
    recording: Path,
    *,
    # None, not subprocess.run: looked up when called, so a monkeypatch of subprocess.run (test_argument_privacy's
    # command_log) sees this call.
    run: RunCommand | None = None,
    free_space_gb: Callable[[Path], int] = free_space_gb,
) -> Path:
    """Write the mono Opus mix of a recording's two tracks beside it.

    The copy is written to ``.<copy name>.part`` in the recording's folder and renamed into place, so a reader
    never sees half a copy. An existing copy is replaced; it is kept when the new one fails. The folder is opened
    once and every file is found through it, so a folder renamed during the copy gets the copy, or loses the part
    file, all the same.

    Parameters
    ----------
    recording
        The saved ``.mka`` with the other side as track 0 and the microphone as track 1.
    run
        Runs ffmpeg; ``subprocess.run`` (looked up when called) when None.
    free_space_gb
        Returns the free space of the recording's folder in whole GB.

    Returns
    -------
    Path
        The listening copy, owner-only, under the folder's name when the copy began.

    Raises
    ------
    ListeningCopyError
        If the free space cannot be checked, there is less than ``MIN_FREE_SPACE_FOR_COPY_GB`` free, a file cannot
        be read or written, or ffmpeg fails or writes nothing. The part file is removed, as it is when an interrupt
        or a ``SystemExit`` ends the copy.
    """
    run_command = subprocess.run if run is None else run
    try:
        available_gb = free_space_gb(recording.parent)
    except OSError as err:
        # The reason only: the error's own text names the recording's folder.
        raise ListeningCopyError(f"the free space could not be checked: {_os_error_reason(err)}") from err
    if available_gb < MIN_FREE_SPACE_FOR_COPY_GB:
        raise ListeningCopyError(
            f"only {available_gb} GB free, and the listening copy needs {MIN_FREE_SPACE_FOR_COPY_GB} GB"
        )
    copy = listening_copy_of(recording)
    part_name = f".{copy.name}.part"
    with _open_meeting_folder(recording.parent) as folder_descriptor:
        try:
            _encode_into(part_name, recording.name, folder_descriptor, run_command)
            _move_into_place(part_name, copy.name, folder_descriptor)
        except BaseException:
            # BaseException so an interrupt, or the SystemExit that the unit's stop signal becomes, cleans up too;
            # it is re-raised.
            _delete_part_file(part_name, folder_descriptor)
            raise
    return copy
