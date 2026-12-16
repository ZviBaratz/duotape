"""The save's jobs: the marks of their work, the listening-copy and transcription units, and the catch-up.

At the end of a save the supervisor marks the work due in the meeting folder, asks once whether the system or the
user manager stops, starts the jobs, and then the catch-up of missed work. Every side effect goes through
``SessionDependencies``.
"""

from __future__ import annotations

import logging
from pathlib import Path

from duotape.due_work import DueKind, DueMark, touch_a_mark_without_costing_the_job
from duotape.listening_copy_job import NO_LISTENING_COPY_SUMMARY, ListeningCopyJob
from duotape.notifications import Urgency
from duotape.package_data import ICON_WARNING
from duotape.session_dependencies import SessionDependencies
from duotape.systemd_units import SESSION_UNIT, UnitError

# The `duotape.session` logger, not this module's own: these lines logged as `duotape.session` before they moved out
# of session.py.
LOGGER = logging.getLogger("duotape.session")
LISTENING_COPY_NOTIFICATION_KEY = "listening-copy"
LISTENING_COPY_UNKNOWN_REASON = "the job could not be prepared"
SESSION_LOG_HINT = f"see 'journalctl --user -u {SESSION_UNIT}'"
# Path-free: an unexpected error's own text may name the meeting's files; the journal gets the traceback.
LISTENING_COPY_UNEXPECTED_REASON = f"an unexpected error stopped it; {SESSION_LOG_HINT}"
# The log line's template when a job's mark cannot be written; the mark's kind fills "%s".
MARK_NOT_WRITTEN_TEMPLATE = "the %s mark could not be written; the job starts all the same"
TRANSCRIPTION_NOT_STARTED_SUMMARY = "Transcription did not start"


class SessionJobs:
    """Marks and starts a save's jobs (the listening copy and the transcription), then the catch-up of missed work.

    Parameters
    ----------
    dependencies
        The session's side effects (see ``SessionDependencies``).
    language
        The session's spoken language, for the transcript and its mark.
    """

    def __init__(self, dependencies: SessionDependencies, language: str) -> None:
        self._dependencies = dependencies
        self._language = language

    def mark_the_jobs_work_due(
        self, listening_copy_job: ListeningCopyJob | None, recording_to_transcribe: Path | None
    ) -> None:
        """Mark in the meeting folder the listening copy and the transcript that the jobs about to start will make.

        Only work is marked: a listening-copy job without a recording only shows "Saved" again with its buttons.

        Parameters
        ----------
        listening_copy_job
            The listening-copy job to start, or None when nothing was saved.
        recording_to_transcribe
            The recording the transcription job is to transcribe, or None when no transcript is made.
        """
        if listening_copy_job is not None and listening_copy_job.recording is not None:
            self._mark_work_due(DueKind.LISTENING_COPY, listening_copy_job.recording)
        if recording_to_transcribe is not None:
            self._mark_work_due(DueKind.TRANSCRIPT, recording_to_transcribe, self._language)

    def _mark_work_due(self, kind: DueKind, recording: Path, language: str | None = None) -> None:
        """Mark a job's work due in the recording's folder, where it stays until the job has made it or said it failed.

        Every mark the session writes goes through here. A mark that cannot be written is logged, never shown: it must
        not cost the job (``touch_a_mark_without_costing_the_job``).

        Parameters
        ----------
        kind
            Which job's work.
        recording
            The recording the job works on, in the meeting folder.
        language
            The spoken language, for a transcript; None for a kind that needs none.
        """
        mark = DueMark(recording.name, language=language, attempts=0)
        touch_a_mark_without_costing_the_job(
            lambda: self._dependencies.mark_work_due(recording.parent, kind, mark),
            kind=kind,
            failure_template=MARK_NOT_WRITTEN_TEMPLATE,
            logger=LOGGER,
        )

    def launch_the_jobs(
        self,
        listening_copy_job: ListeningCopyJob | None,
        recording_to_transcribe: Path | None,
        *,
        is_shutting_down: bool,
    ) -> None:
        """Start the listening-copy unit, then the transcription unit, unless the system or the user manager stops.

        While either stops, a job started now would be killed within seconds, and its refusal could not be shown.
        Its mark, already written, keeps the work due for the next start; "Saved" still says a transcript follows.

        Parameters
        ----------
        listening_copy_job
            The listening-copy job, or None when nothing was saved.
        recording_to_transcribe
            The recording to transcribe, or None when no transcript is made.
        is_shutting_down
            Whether the system or the user manager stops.
        """
        if listening_copy_job is None and recording_to_transcribe is None:
            return
        if is_shutting_down:
            LOGGER.info("the system or the user manager is stopping: no job starts now, and the work stays marked due")
            return
        if listening_copy_job is not None:
            self._launch_listening_copy(listening_copy_job)
        if recording_to_transcribe is not None:
            self._launch_transcription(recording_to_transcribe)

    def is_shutting_down(self) -> bool:
        """Return whether the system or the user manager stops; a check that fails says no, so the jobs start.

        It is asked once per stop, after the marks are written: the jobs and the catch-up go by the same answer.
        """
        try:
            return self._dependencies.is_shutting_down()
        except Exception:  # noqa: BLE001  (fault isolation: the check must never cost the jobs it guards)
            LOGGER.exception("cannot tell whether the system is shutting down; the jobs start")
            return False

    def start_the_catch_up(self, *, is_shutting_down: bool) -> None:
        """Start the catch-up of missed work, unless the system or the user manager stops; a failure is only logged.

        The catch-up starts again the jobs that an earlier logout, power-off or crash cut short. It runs in a unit of
        its own and waits for this session's unit to end before it reads any mark, so it never starts this save's
        jobs in place of the ones just started. Whatever goes wrong here, the save is done and stays as it ended.

        Parameters
        ----------
        is_shutting_down
            Whether the system or the user manager stops: the catch-up then waits for the next start.
        """
        if is_shutting_down:
            LOGGER.info(
                "the system or the user manager is stopping: the catch-up of missed work waits for the next start"
            )
            return
        try:
            self._dependencies.start_catch_up()
        except (UnitError, OSError) as err:  # systemd refused it, or systemd-run could not run; neither names a meeting
            LOGGER.warning("the catch-up of missed work did not start: %s", err)
        except Exception:  # noqa: BLE001  (fault isolation: the catch-up must never cost the save that started it)
            LOGGER.exception("the catch-up of missed work did not start")

    def _launch_listening_copy(self, job: ListeningCopyJob) -> None:
        """Start the listening-copy unit; say so, without alarm, when it cannot start.

        Whatever goes wrong here, the stop sequence goes on to the transcription.

        Parameters
        ----------
        job
            The recording to copy (None when there is no copy to make) and the "Saved" notice to show with buttons.
            Their paths are never put in the "No listening copy" notification.
        """
        try:
            self._dependencies.launch_listening_copy(job)
        except UnitError as err:  # the unit refused to start; its text names the unit, not the meeting
            LOGGER.warning("the listening copy did not start: %s", err)
            self._show_no_listening_copy(str(err), job)
        except OSError as err:  # the job file could not be written; `str(err)` would name its path
            self._show_no_listening_copy(err.strerror or LISTENING_COPY_UNKNOWN_REASON, job)
        except Exception:  # noqa: BLE001  (fault isolation: the copy is optional, the transcription after it is not)
            LOGGER.exception("the listening copy did not start")
            self._show_no_listening_copy(LISTENING_COPY_UNEXPECTED_REASON, job)

    def _show_no_listening_copy(self, reason: str, job: ListeningCopyJob) -> None:
        """Say, at normal urgency, that no listening copy is coming and why; only when a copy was due.

        A save without a copy to make (one track, or video only) started the unit only to show "Saved" with its
        buttons; its failure to start is logged, since no copy was ever promised.

        Parameters
        ----------
        reason
            Why the copy's unit did not start; it never names the meeting's files.
        job
            The job whose unit did not start; ``job.recording`` is None when no copy was due.
        """
        if job.recording is None:
            LOGGER.warning("the buttons unit did not start, and no listening copy was due: %s", reason)
            return
        self._dependencies.notifier.show(
            LISTENING_COPY_NOTIFICATION_KEY,
            NO_LISTENING_COPY_SUMMARY,
            reason,
            urgency=Urgency.NORMAL,
            icon=ICON_WARNING,
        )

    def _launch_transcription(self, recording: Path) -> None:
        try:
            self._dependencies.launch_transcription(recording, self._language)
        except (UnitError, OSError) as err:  # the unit refused to start, or its job file could not be written
            LOGGER.warning("the transcription did not start: %s", err)  # kept even when the notice cannot show
            self._dependencies.notifier.show(
                "transcript", TRANSCRIPTION_NOT_STARTED_SUMMARY, str(err), urgency=Urgency.CRITICAL, icon=ICON_WARNING
            )
