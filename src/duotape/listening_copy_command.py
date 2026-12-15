"""The listening-copy unit's command: the copy a job file asks for, then "Saved" shown again with its buttons."""

from __future__ import annotations

import argparse
import logging
from pathlib import Path

from duotape.button_notice import saved_buttons
from duotape.cli_dependencies import CliDependencies
from duotape.due_work import DueKind
from duotape.job_marks import (
    StopSignalExit,
    clear_the_due_mark,
    count_an_attempt,
    settle_the_mark_after_a_stop,
    stop_signal_exits,
)
from duotape.listening_copy_job import NO_LISTENING_COPY_SUMMARY, ListeningCopyJob
from duotape.notifications import Urgency
from duotape.package_data import ICON_WARNING

# The `duotape` logger, not this module's own: these lines logged as `duotape` before they moved out of cli.py.
LOGGER = logging.getLogger("duotape")
LOSSLESS_RECORDING_COMPLETE_MESSAGE = "The lossless recording is complete."
UNEXPECTED_LISTENING_COPY_FAILURE_REASON = "An unexpected error stopped the listening copy"
UNREADABLE_JOB_REASON = "The listening copy's job could not be read"


def _notify_no_listening_copy(reason: str, dependencies: CliDependencies) -> int:
    """Tell the user no listening copy is coming, and that the lossless recording is safe; return the exit code."""
    reason_sentence = reason if reason.endswith(".") else f"{reason}."
    notification_body = f"{reason_sentence} {LOSSLESS_RECORDING_COMPLETE_MESSAGE}"
    dependencies.notify(NO_LISTENING_COPY_SUMMARY, notification_body, Urgency.NORMAL, icon=ICON_WARNING)
    return 1


def _serve_saved_buttons(job: ListeningCopyJob, copy_path: Path | None, dependencies: CliDependencies) -> None:
    """Show "Saved" again with its buttons, unless there is no "Saved", nothing to replace or nowhere to open.

    The copy is written through a directory descriptor, so the meeting folder can be renamed while it is made. A
    folder or a copy that is gone then gets no button: the plain "Saved" stays. A copy the catch-up of missed work
    made has no "Saved" at all; it shows up as "Play" under "Recent recordings".

    Parameters
    ----------
    job
        The job, whose notice is shown again and whose folder "Open folder" opens.
    copy_path
        The listening copy that was written, or None when there is none.
    dependencies
        Where the buttons are served.
    """
    saved_notice = job.saved_notice
    if saved_notice is None:
        return
    if saved_notice.replaces_id == 0:
        # The server never kept the notification (it came through notify-send), so there is none to replace.
        return
    if not job.folder.is_dir():
        return
    playable_copy = copy_path if copy_path is not None and copy_path.exists() else None
    dependencies.serve_buttons(saved_notice, saved_buttons(job.folder, playable_copy))


def command_listening_copy(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Write the listening copy a job file asks for, then show "Saved" again with its buttons.

    This is the listening-copy unit's command. A recording with no two tracks has no copy to write. A stop signal
    during the copy deletes its part file and ends the process with ``TERMINATED_EXIT_CODE``. A job that cannot be
    read, or one the catch-up of missed work started, has no notice to show again, so it serves no buttons; every
    other end serves them, with Play only when a copy exists. A failed copy says "No listening copy" either way.

    The copy's mark in the meeting folder (``due_work.py``) gets an attempt counted as the copy begins, and is removed
    once the copy is written or its failure reported. A stop signal leaves it, unless the copy was stopped by hand
    (``settle_the_mark_after_a_stop``).
    """
    from duotape.job_files import JobFileError
    from duotape.listening_copy import ListeningCopyError, write_listening_copy
    from duotape.listening_copy_job import take_listening_copy_job

    try:
        job = take_listening_copy_job(arguments.job)
    except JobFileError as err:
        # The error text can name the job file's path; the journal gets it, the notification does not.
        LOGGER.error("%s", err)
        return _notify_no_listening_copy(UNREADABLE_JOB_REASON, dependencies)
    copy_path: Path | None = None
    exit_code = 0
    if job.recording is not None:
        try:
            with stop_signal_exits():
                try:
                    # Inside the stop signal's scope, so a stop while the mark is written leaves no temporary file.
                    count_an_attempt(job.recording, DueKind.LISTENING_COPY)
                    copy_path = write_listening_copy(job.recording)
                except StopSignalExit:
                    # Still inside it, so a second stop signal during the managers' check ends the job the same way.
                    settle_the_mark_after_a_stop(job.recording, DueKind.LISTENING_COPY, dependencies)
                    raise
        except ListeningCopyError as err:
            # Its message is safe to show: it holds no path.
            LOGGER.error("no listening copy: %s", err)
            # A reported failure is final, as after a stop: a retry could say "No listening copy" again at every start.
            clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
            exit_code = _notify_no_listening_copy(str(err), dependencies)
        except Exception:  # noqa: BLE001  (process boundary: the job runs unattended, in a unit of its own)
            # The notification is the only way the job can say it failed; the traceback may name paths, so only the
            # journal gets it.
            LOGGER.exception("the listening copy failed unexpectedly")
            clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
            exit_code = _notify_no_listening_copy(UNEXPECTED_LISTENING_COPY_FAILURE_REASON, dependencies)
        else:
            # The unit's output is the journal, which only its owner reads; the live check looks for the path there.
            LOGGER.info("listening copy written: %s", copy_path)
            clear_the_due_mark(job.recording, DueKind.LISTENING_COPY)
    _serve_saved_buttons(job, copy_path, dependencies)
    return exit_code
