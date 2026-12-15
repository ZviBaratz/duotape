"""``duotape transcribe``: a recording transcribed locally, in a terminal or in the transcription unit."""

from __future__ import annotations

import argparse
import contextlib
import logging
import os
import sys
from pathlib import Path

from duotape.button_notice import ButtonNotice, transcript_buttons
from duotape.cli_dependencies import CliDependencies
from duotape.config import Settings
from duotape.due_work import DueKind
from duotape.job_marks import (
    StopSignalExit,
    clear_the_due_mark,
    count_an_attempt,
    settle_the_mark_after_a_stop,
    stop_signal_exits,
)
from duotape.notifications import Urgency
from duotape.package_data import ICON_APP, ICON_WARNING
from duotape.recording_folder import folder_started_at
from duotape.transcription_phase import TranscriptionPhase, TranscriptionProgress, remove_phase, write_phase

# The `duotape` logger, not this module's own: these lines logged as `duotape` before they moved out of cli.py.
LOGGER = logging.getLogger("duotape")
CALL_END_POLL_INTERVAL_S = 15
CALL_END_WAIT_LIMIT_S = 2 * 3600
RECORDING_STARTED_TIME_FORMAT = "%H:%M"
TRANSCRIPT_READY_SUMMARY = "Transcript ready"


def _wait_for_call_end(settings: Settings, wait_limit_s: float, dependencies: CliDependencies) -> float:
    """Hold the transcription while another app captures a microphone, so it never shares the GPU with a call.

    It stops waiting after ``wait_limit_s``, and when PipeWire cannot be read; the transcription then goes on anyway.
    A limit of 0 checks nothing.

    Parameters
    ----------
    settings
        The apps whose microphone use is not a call.
    wait_limit_s
        The longest wait, on ``dependencies.monotonic_clock``.
    dependencies
        The call check, the clock and the sleep between checks.

    Returns
    -------
    float
        The seconds this wait took, so that a later wait can be given what is left of the budget.
    """
    from duotape.pipewire_graph import PipeWireError

    wait_start_s = dependencies.monotonic_clock()
    deadline_s = wait_start_s + wait_limit_s
    while dependencies.monotonic_clock() < deadline_s:
        try:
            is_call = dependencies.is_call_running(settings)
        except PipeWireError as err:
            LOGGER.warning("cannot check for a call: %s", err)
            break
        if not is_call:
            break
        dependencies.sleep(CALL_END_POLL_INTERVAL_S)
    return dependencies.monotonic_clock() - wait_start_s


def _report_transcription_failure(failure: str, arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Print why the transcription failed, notify if asked to, and return the failure exit code."""
    print(f"duotape: {failure}", file=sys.stderr)
    if arguments.notify:
        dependencies.notify("Transcription failed", failure, Urgency.CRITICAL, icon=ICON_WARNING)
    return 1


def _print_progress(message: str) -> None:
    """Print a progress line on stderr, where the transcript's path on stdout stays clean."""
    print(f"duotape: {message}", file=sys.stderr)


def command_transcribe(arguments: argparse.Namespace, dependencies: CliDependencies) -> int:
    """Transcribe a recording locally.

    The transcription unit (``--job``) makes one transcript at a time: once the call has ended, it waits for the
    transcription turn and holds it until its transcript is written or its failure reported, then lets it go before
    "Transcript ready" serves its buttons. With the turn taken, it waits for a call that began meanwhile to end too.
    Both waits for the call share one ``CALL_END_WAIT_LIMIT_S`` budget: the second gets what the first left. The wait
    for the turn does not count against it.

    The unit also keeps the transcript's mark in the meeting folder (``due_work.py``). It counts an attempt on it as it
    begins to make the transcript, after both waits, and removes it once the transcript is written or its failure
    reported. A recording that is not a file leaves the mark as it is, and so does a stop signal, unless the job was
    stopped by hand (``settle_the_mark_after_a_stop``). A terminal transcription has no mark.

    Only the unit's whisper.cpp runs have a time limit (``whisper_time_limit.py``): one still working after four times
    the length of its audio, and at least 30 minutes, is stopped and reported as "Transcription failed", and its mark
    removed like any reported failure's, so it is not tried again. A terminal transcription has no limit.
    """
    from duotape.transcription import TranscriptionError, transcribe_recording
    from duotape.transcription_job import TranscriptionJobError, take_transcription_job

    settings = dependencies.load_settings()
    if arguments.job is not None:
        try:
            job = take_transcription_job(arguments.job)
        except TranscriptionJobError as err:
            return _report_transcription_failure(str(err), arguments, dependencies)
        recording = job.recording
        language = job.language
    else:
        recording = arguments.recording.expanduser().resolve()
        language = arguments.language or settings.language
    if not recording.is_file():
        print(f"duotape: no such recording: {recording}", file=sys.stderr)
        return 1
    is_unit = arguments.job is not None
    own_pid = os.getpid()
    # The unit is stopped with SIGTERM (logout, shutdown, a stop): as SystemExit it unwinds, so the phase file is
    # removed, a running ffmpeg is ended by subprocess.run and a running whisper.cpp by run_with_time_limit (both
    # reaped first), and the work folder is removed by hold_work_folder.
    stop_signal_scope = stop_signal_exits() if is_unit else contextlib.nullcontext()
    with stop_signal_scope:
        try:
            # The waits for calls share one budget; once it is spent, the transcript is made.
            first_call_wait_s = 0.0
            if arguments.wait_for_call_end:
                if is_unit:
                    _say_transcription_phase(dependencies, own_pid, TranscriptionPhase.WAITING, recording)
                first_call_wait_s = _wait_for_call_end(settings, CALL_END_WAIT_LIMIT_S, dependencies)
            # One transcript at a time: a unit waits here, still saying it waits, while another makes its transcript.
            # A transcription typed in a terminal takes no turn, because waiting there would need words of its own.
            transcription_turn = (
                dependencies.hold_transcription_turn(dependencies.paths) if is_unit else contextlib.nullcontext()
            )
            with transcription_turn:
                if is_unit and arguments.wait_for_call_end:
                    # A call may have begun while another transcription held the turn; this one still says it waits.
                    # Only time spent waiting for calls is charged: the wait for the turn may be longer than 2 hours.
                    call_wait_left_s = max(0.0, CALL_END_WAIT_LIMIT_S - first_call_wait_s)
                    _wait_for_call_end(settings, call_wait_left_s, dependencies)
                if is_unit:
                    # The run begins its work now, so it costs an attempt; a run stopped while it waited cost none.
                    count_an_attempt(recording, DueKind.TRANSCRIPT)
                    _say_transcription_phase(dependencies, own_pid, TranscriptionPhase.MAKING, recording)
                # The job runs in a unit whose output is the journal, where progress lines would only add noise. Only
                # its whisper.cpp runs have a time limit: one that hung would hold up every later transcript, while a
                # transcription typed in a terminal can be stopped with Ctrl+C.
                try:
                    if is_unit:
                        transcript_path = transcribe_recording(
                            recording, language, settings, arguments.output, limit_whisper_time=True
                        )
                    else:
                        transcript_path = transcribe_recording(
                            recording, language, settings, arguments.output, report_progress=_print_progress
                        )
                except TranscriptionError as err:
                    if is_unit:
                        # A reported failure is final, as after a stop: a retry could say "Transcription failed"
                        # again at every start. A whisper.cpp run stopped at its time limit is one too.
                        clear_the_due_mark(recording, DueKind.TRANSCRIPT)
                    return _report_transcription_failure(str(err), arguments, dependencies)
                except Exception as err:  # noqa: BLE001  (process boundary: the job runs unattended, in a unit of its own)
                    # Its notification is the only way the job can say it failed; a journal traceback is not enough.
                    LOGGER.exception("the transcription failed unexpectedly")
                    unexpected_failure = f"unexpected error: {type(err).__name__}: {err}"
                    if is_unit:
                        clear_the_due_mark(recording, DueKind.TRANSCRIPT)
                    return _report_transcription_failure(unexpected_failure, arguments, dependencies)
                if is_unit:
                    clear_the_due_mark(recording, DueKind.TRANSCRIPT)
        except StopSignalExit:
            # Only a unit turns its stop signal into this exit, wherever it waits or makes the transcript. Still inside
            # the stop signal's scope, so a second stop signal during the managers' check ends the job the same way.
            settle_the_mark_after_a_stop(recording, DueKind.TRANSCRIPT, dependencies)
            raise
        finally:
            if is_unit:
                _remove_transcription_phase(dependencies, own_pid)
    print(f"Transcript: {transcript_path}")
    if arguments.notify:
        _announce_transcript(transcript_path, arguments, dependencies)
    return 0


def _say_transcription_phase(
    dependencies: CliDependencies, pid: int, phase: TranscriptionPhase, recording: Path
) -> None:
    """Write this unit's phase file, with the recording's start time when its folder's name carries one.

    A phase the tray cannot show is not worth failing the transcription for, so a write error is only logged.
    """
    started_at = folder_started_at(recording.parent)
    recording_started = started_at.strftime(RECORDING_STARTED_TIME_FORMAT) if started_at else ""
    try:
        write_phase(dependencies.paths, pid, TranscriptionProgress(phase, recording_started))
    except OSError as err:
        LOGGER.warning("cannot say the transcription's phase: %s", err)


def _remove_transcription_phase(dependencies: CliDependencies, pid: int) -> None:
    """Remove this unit's phase file; an error is only logged, so it never replaces the transcription's result."""
    try:
        remove_phase(dependencies.paths, pid)
    except OSError as err:
        LOGGER.warning("cannot remove the transcription's phase file: %s", err)


def _announce_transcript(transcript: Path, arguments: argparse.Namespace, dependencies: CliDependencies) -> None:
    """Say the transcript is ready: with buttons in the transcription unit, as a plain notification elsewhere.

    The unit (``--job``) can wait for a click; a terminal command must not, so it only notifies. The plain
    notification is also the fallback when the transcript is gone (moved or deleted since it was written), so no
    button points at a missing file, and when no buttons can be shown.

    Parameters
    ----------
    transcript
        The transcript that was written.
    arguments
        The parsed ``transcribe`` command line.
    dependencies
        Where the notification or the buttons go.
    """
    if arguments.job is not None and transcript.is_file():
        notice = ButtonNotice(TRANSCRIPT_READY_SUMMARY, str(transcript), ICON_APP, Urgency.NORMAL)
        if dependencies.serve_buttons(notice, transcript_buttons(transcript)):
            return
    dependencies.notify(TRANSCRIPT_READY_SUMMARY, str(transcript))
