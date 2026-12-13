"""The catch-up of missed work: the transcripts and listening copies that a logout, a power-off or a crash cut short.

A save marks in the meeting folder the work its jobs are to do (``due_work.py``), and a job removes its mark once its
output is written or its failure reported, so a mark left behind is work that was cut short. The catch-up runs in a
unit of its own, ``duotape-catch-up``, at the end of every save and when the tray app starts. It reads the marks of
every meeting folder, newest first, by the rules of the tray's recent meetings, and for each one:

- starts its job again, exactly as a save does;
- or gives it up, with a log line only: the recording is gone or is not a regular file, the job's output is there
  already, the mark cannot be used, the job began its work ``MAX_JOB_ATTEMPTS`` times without finishing, or, for a
  transcript, transcription is turned off or whisper.cpp is not set up for its language;
- or leaves it as it is: its job runs (only that job counts or removes it), or a newer duotape wrote it.

Before it reads a folder's marks, it removes the work folders that killed transcriptions left there
(``transcription_work_folder.py``): a transcription given up, or never due again, would otherwise keep that copy of
the meeting's audio for good. The lock of a live transcription's work folder keeps it, a hand-typed one's too.

It shows nothing of its own. A transcription it starts says what one started by a save says; a listening copy it
starts shows no "Saved", which would announce a save that did not just happen, and appears as "Play" under "Recent
recordings". The jobs start newest first, but nothing keeps that order after: transcripts take turns
(``transcription_turn.py``), and the turn goes to whichever waiting job the kernel wakes first.

While a recording starts or runs, the catch-up does nothing: that recording's save runs it again. While a save is
under way it waits, for at most ``SAVE_END_WAIT_LIMIT_S``, for the save's unit to end before it reads any mark. A save
marks its work before it starts its own jobs; a catch-up that read those marks first would start the listening copy
without the "Saved" notice that the save has just shown, and the save's own start, refused, would leave that notice
without its buttons. The save starts the catch-up at its very end, while its unit still stops, so that catch-up waits
the moment it takes the unit to end.

The session's state, the clock, the listing of the meeting folders, the units and the launches go through
``CatchUpDependencies``. The marks and the files of a meeting folder are read and removed directly
(``due_work.py``), so tests use real folders. The module needs no PyGObject.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypeAlias

from duotape.config import ConfigError, Settings
from duotape.due_work import (
    MAX_JOB_ATTEMPTS,
    DueKind,
    DueMark,
    InvalidMark,
    UnknownVersion,
    clear_due_mark,
    due_recording,
    read_due_mark,
)
from duotape.listening_copy_job import ListeningCopyJob, launch_listening_copy_unit
from duotape.recent_recordings import list_meeting_folders
from duotape.recording_folder import FOLDER_TIMESTAMP_LENGTH, listening_copy_of
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import (
    ACTIVATING_STATE,
    ACTIVE_STATE,
    CATCH_UP_UNIT,
    DEACTIVATING_STATE,
    LISTENING_COPY_UNIT_PREFIX,
    SESSION_STOP_TIMEOUT_S,
    TRANSCRIBE_UNIT_PREFIX,
    UnitError,
    UnitStarter,
    build_systemd_run_command,
    catch_up_unit_properties,
    is_refused_unit_running,
    is_shutting_down,
    is_unit_loaded,
    job_unit_name,
    start_transient_unit,
)
from duotape.transcription import default_transcript_path, missing_transcriber_files
from duotape.transcription_job import launch_transcription_unit
from duotape.transcription_work_folder import remove_leftover_work_folders

__all__ = [
    "CATCH_UP_COMMAND",
    "CATCH_UP_DESCRIPTION",
    "SAVE_END_POLL_INTERVAL_S",
    "SAVE_END_WAIT_LIMIT_S",
    "CatchUpDependencies",
    "DropMark",
    "DueWorkDecision",
    "LaunchListeningCopy",
    "LaunchTranscript",
    "LeaveMark",
    "build_catch_up_run_command",
    "catch_up_command",
    "decide_due_work",
    "production_catch_up_dependencies",
    "run_catch_up",
    "start_catch_up_unit",
]

LOGGER = logging.getLogger(__name__)
# The hidden command the catch-up's unit runs.
CATCH_UP_COMMAND = "_catch-up"
CATCH_UP_DESCRIPTION = "duotape catch-up"
# The session unit's states while a recording starts or runs: the catch-up then does nothing.
RECORDING_STATES = frozenset({ACTIVATING_STATE, ACTIVE_STATE, "reloading"})
# The session unit's state while a save (or a discard) ends: the catch-up waits for the unit to end.
SAVING_STATE = DEACTIVATING_STATE
# A save's unit ends after its stop sequence, which systemd gives SESSION_STOP_TIMEOUT_S, and after its after-session
# step, which closes an OBS left open within this allowance.
AFTER_SESSION_ALLOWANCE_S = 60
SAVE_END_WAIT_LIMIT_S = SESSION_STOP_TIMEOUT_S + AFTER_SESSION_ALLOWANCE_S
SAVE_END_POLL_INTERVAL_S = 1
# A folder's work starts in the order a save starts it: the listening copy, then the transcript.
DUE_KINDS_IN_LAUNCH_ORDER = (DueKind.LISTENING_COPY, DueKind.TRANSCRIPT)
# Each kind of job's unit prefix; its unit is named after its meeting folder (``systemd_units.job_unit_name``).
JOB_UNIT_PREFIXES: Mapping[DueKind, str] = {
    DueKind.TRANSCRIPT: TRANSCRIBE_UNIT_PREFIX,
    DueKind.LISTENING_COPY: LISTENING_COPY_UNIT_PREFIX,
}


@dataclass
class CatchUpDependencies:
    """Every side effect of the catch-up, injectable for tests.

    Attributes
    ----------
    load_settings
        Loads the config; raises ``ConfigError`` when it cannot.
    read_session_state
        Returns the session unit's ActiveState; raises ``UnitError`` (or ``OSError``) when systemd cannot be asked.
    is_shutting_down
        Whether the system or the user's systemd manager is stopping (``systemd_units.is_shutting_down``).
    list_meeting_folders
        Every meeting folder in a recordings folder, newest first (``recent_recordings.list_meeting_folders``).
    is_job_running
        Whether the unit of a kind of job for a meeting folder is loaded; raises ``UnitError`` when systemd cannot
        be asked.
    is_transcriber_ready
        Whether whisper.cpp and the models for a spoken language (the second argument) are in place.
    launch_transcription
        Starts the transcription of a recording in a language, as a save does (``launch_transcription_unit``);
        returns False when the folder's transcription unit was loaded already, so nothing was started.
    launch_listening_copy
        Starts the listening-copy unit for a job, as a save does (``launch_listening_copy_unit``); returns False
        when the folder's listening-copy unit was loaded already, so nothing was started.
    remove_leftover_work_folders
        Removes the work folders that killed transcriptions left in a meeting folder, and never one a live
        transcription holds (``transcription_work_folder.remove_leftover_work_folders``); it logs its failures.
    sleep, monotonic_clock
        The sleep between two looks at a save under way, and seconds that only go forward.
    """

    load_settings: Callable[[], Settings]
    read_session_state: Callable[[], str]
    is_shutting_down: Callable[[], bool]
    list_meeting_folders: Callable[[Path], list[Path]]
    is_job_running: Callable[[DueKind, Path], bool]
    is_transcriber_ready: Callable[[Settings, str], bool]
    launch_transcription: Callable[[Path, str], bool]
    launch_listening_copy: Callable[[ListeningCopyJob], bool]
    remove_leftover_work_folders: Callable[[Path], None]
    sleep: Callable[[float], None]
    monotonic_clock: Callable[[], float]


@dataclass(frozen=True)
class LaunchTranscript:
    """Start the transcription of a recording again.

    Attributes
    ----------
    recording
        The recording, in its meeting folder.
    language
        The spoken language the mark holds.
    """

    recording: Path
    language: str


@dataclass(frozen=True)
class LaunchListeningCopy:
    """Start the listening copy of a recording again, with no "Saved" notice to show.

    Attributes
    ----------
    recording
        The recording, in its meeting folder.
    """

    recording: Path


@dataclass(frozen=True)
class DropMark:
    """Give the work up: remove its mark, with a log line only.

    Attributes
    ----------
    reason
        Why, for the log line; it names no path.
    """

    reason: str


@dataclass(frozen=True)
class LeaveMark:
    """Leave the mark as it is and start nothing.

    Attributes
    ----------
    reason
        Why, for the log line; it names no path.
    """

    reason: str


# What the catch-up does with one mark.
DueWorkDecision: TypeAlias = LaunchTranscript | LaunchListeningCopy | DropMark | LeaveMark


def run_catch_up(dependencies: CatchUpDependencies) -> int:
    """Start again, give up or leave the work due in every meeting folder; the catch-up unit's command.

    Parameters
    ----------
    dependencies
        Every side effect.

    Returns
    -------
    int
        0, also when there was nothing to do or something could not be done: every such case is logged, and the
        work it concerns stays marked for the next catch-up.
    """
    try:
        settings = dependencies.load_settings()
    except ConfigError as err:
        LOGGER.warning("the config cannot be read, so nothing is caught up: %s", err)
        return 0
    if not _is_free_of_a_session(dependencies):
        return 0
    if dependencies.is_shutting_down():
        LOGGER.info("the system or the user manager is stopping, so nothing is caught up now")
        return 0
    try:
        meeting_folders = dependencies.list_meeting_folders(settings.recordings_dir)
    except OSError as err:
        # The reason only, as everywhere in the journal: the error's own text names the folder.
        LOGGER.warning("cannot list the recordings folder, so nothing is caught up: %s", err.strerror)
        return 0
    for folder in meeting_folders:
        _remove_leftover_work_folders(folder, dependencies)
        for kind in DUE_KINDS_IN_LAUNCH_ORDER:
            _catch_up_on_one_mark(folder, kind, settings, dependencies)
    return 0


def _is_free_of_a_session(dependencies: CatchUpDependencies) -> bool:
    """Return whether no recording starts, runs or saves, once a save under way has ended; log why not.

    Parameters
    ----------
    dependencies
        The session unit's state, the clock and the sleep.

    Returns
    -------
    bool
        False while a recording starts or runs (its save runs the catch-up again), when a save outlasts
        ``SAVE_END_WAIT_LIMIT_S``, and when the session unit's state cannot be told.
    """
    try:
        session_state = _session_state_once_a_save_ends(dependencies)
    except (UnitError, OSError) as err:
        LOGGER.warning("cannot tell whether a recording runs, so nothing is caught up: %s", err)
        return False
    if session_state == SAVING_STATE:
        LOGGER.info("a save did not end within %s s, so its work waits for the next catch-up", SAVE_END_WAIT_LIMIT_S)
        return False
    if session_state in RECORDING_STATES:
        LOGGER.info("a recording runs; the end of its save catches up")
        return False
    return True


def _session_state_once_a_save_ends(dependencies: CatchUpDependencies) -> str:
    """Return the session unit's state, after waiting out a save under way for at most ``SAVE_END_WAIT_LIMIT_S``.

    Parameters
    ----------
    dependencies
        The session unit's state, the clock and the sleep.

    Raises
    ------
    UnitError
        If systemd cannot be asked (``OSError`` too, when ``systemctl`` cannot run).
    """
    deadline_s = dependencies.monotonic_clock() + SAVE_END_WAIT_LIMIT_S
    session_state = dependencies.read_session_state()
    while session_state == SAVING_STATE and dependencies.monotonic_clock() < deadline_s:
        dependencies.sleep(SAVE_END_POLL_INTERVAL_S)
        session_state = dependencies.read_session_state()
    return session_state


def _remove_leftover_work_folders(folder: Path, dependencies: CatchUpDependencies) -> None:
    """Remove the work folders that killed transcriptions left in a meeting folder; a failure is only logged.

    Parameters
    ----------
    folder
        The meeting folder.
    dependencies
        The removal of the leftovers.
    """
    try:
        dependencies.remove_leftover_work_folders(folder)
    except Exception:  # noqa: BLE001  (fault isolation: a leftover must never cost any folder's work)
        LOGGER.exception("the removal of the leftover work folders of %s failed", _folder_label(folder))


def _catch_up_on_one_mark(folder: Path, kind: DueKind, settings: Settings, dependencies: CatchUpDependencies) -> None:
    """Decide on a folder's mark of one kind and carry the decision out; a failure is logged and goes no further.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.
    settings
        Whether and how transcripts are made.
    dependencies
        The units and the launches.
    """
    try:
        _decide_and_carry_out(folder, kind, settings, dependencies)
    except Exception:  # noqa: BLE001  (fault isolation: one folder's failure must never cost another folder's work)
        LOGGER.exception("the catch-up of the %s job of %s failed", kind, _folder_label(folder))


def _decide_and_carry_out(folder: Path, kind: DueKind, settings: Settings, dependencies: CatchUpDependencies) -> None:
    """Read a folder's mark of one kind, decide what to do with it, and do it.

    A mark that cannot be read, or whose job cannot be told running or not, is logged and left as it is.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.
    settings
        Whether and how transcripts are made.
    dependencies
        Whether a job runs, whether whisper.cpp is ready, and the launches.
    """
    folder_label = _folder_label(folder)
    try:
        reading = read_due_mark(folder, kind)
    except OSError as err:
        LOGGER.warning("cannot read the %s mark of %s, which is left as it is: %s", kind, folder_label, err.strerror)
        return
    if reading is None:
        return
    try:
        decision = decide_due_work(
            kind,
            reading,
            folder,
            settings,
            is_job_running=dependencies.is_job_running,
            is_transcriber_ready=dependencies.is_transcriber_ready,
        )
    except UnitError as err:
        LOGGER.warning("cannot tell whether the %s job of %s runs, so its mark is left: %s", kind, folder_label, err)
        return
    if isinstance(decision, LeaveMark):
        LOGGER.info("the %s mark of %s is left as it is: %s", kind, folder_label, decision.reason)
    elif isinstance(decision, DropMark):
        _give_up(folder, kind, decision.reason)
    else:
        _start_the_job_again(decision, folder, kind, dependencies)


def decide_due_work(
    kind: DueKind,
    reading: DueMark | InvalidMark | UnknownVersion,
    folder: Path,
    settings: Settings,
    *,
    is_job_running: Callable[[DueKind, Path], bool],
    is_transcriber_ready: Callable[[Settings, str], bool],
) -> DueWorkDecision:
    """Decide what to do with a mark found in a meeting folder.

    A newer duotape's mark is left alone, and so is a mark whose job runs: only that job counts or removes it. The
    rest is given up when it cannot be used, its recording is gone or is not a regular file, its output is there
    already, its job began its work ``MAX_JOB_ATTEMPTS`` times, or, for a transcript, transcription is turned off or
    whisper.cpp is not set up for its language. What is left is started again.

    Parameters
    ----------
    kind
        Which job's mark.
    reading
        What reading the mark found (``due_work.read_due_mark``), when there is a mark.
    folder
        The meeting folder that holds the mark.
    settings
        Whether transcripts are made, and with which whisper.cpp.
    is_job_running
        Whether the unit of a kind of job for a folder is loaded; may raise ``UnitError``.
    is_transcriber_ready
        Whether whisper.cpp and the model for a language are in place.

    Returns
    -------
    DueWorkDecision
        What to do with the mark.

    Raises
    ------
    UnitError
        If ``is_job_running`` cannot tell.
    """
    if isinstance(reading, UnknownVersion):
        return LeaveMark(f"a newer duotape wrote it (version {reading.version})")
    if is_job_running(kind, folder):
        return LeaveMark("its job runs")
    if isinstance(reading, InvalidMark):
        return DropMark(f"the mark cannot be used: {reading.reason}")
    recording = due_recording(folder, reading)
    if recording is None:
        return DropMark("its recording is gone, or is not a regular file")
    if os.path.lexists(_output_of(kind, recording)):
        return DropMark("its output is there already")
    if reading.attempts >= MAX_JOB_ATTEMPTS:
        return DropMark(f"its job began {reading.attempts} times without finishing")
    if kind is DueKind.LISTENING_COPY:
        return LaunchListeningCopy(recording)
    return _decide_transcript(recording, reading.language, settings, is_transcriber_ready)


def _decide_transcript(
    recording: Path,
    language: str | None,
    settings: Settings,
    is_transcriber_ready: Callable[[Settings, str], bool],
) -> DueWorkDecision:
    """Decide on a transcript that is still due: started again, unless transcription is off or not set up for it.

    Parameters
    ----------
    recording
        The recording to transcribe.
    language
        The spoken language its mark holds (a transcript's mark always holds one).
    settings
        Whether transcripts are made, and with which whisper.cpp.
    is_transcriber_ready
        Whether whisper.cpp and the model for a language are in place.
    """
    if not settings.transcribe_after_stop:
        return DropMark("transcription is turned off")
    if language is None or not is_transcriber_ready(settings, language):
        return DropMark("whisper.cpp is not set up for its language")
    return LaunchTranscript(recording, language)


def _output_of(kind: DueKind, recording: Path) -> Path:
    """Return the file a kind of job writes for a recording: its transcript, or its listening copy."""
    if kind is DueKind.TRANSCRIPT:
        return default_transcript_path(recording)
    return listening_copy_of(recording)


def _give_up(folder: Path, kind: DueKind, reason: str) -> None:
    """Remove a mark whose work is given up, with a log line only; a mark that cannot be removed is only logged.

    Parameters
    ----------
    folder
        The meeting folder.
    kind
        Which job's mark.
    reason
        Why it is given up; it names no path.
    """
    folder_label = _folder_label(folder)
    try:
        clear_due_mark(folder, kind)
    except OSError as err:
        LOGGER.warning("cannot remove the %s mark of %s (%s): %s", kind, folder_label, reason, err.strerror)
        return
    LOGGER.info("gave up the %s job of %s: %s", kind, folder_label, reason)


def _start_the_job_again(
    decision: LaunchTranscript | LaunchListeningCopy, folder: Path, kind: DueKind, dependencies: CatchUpDependencies
) -> None:
    """Start a job again, as a save does; one that does not start is logged, and its mark stays as it was.

    A launch that never ran is not an attempt, so the mark is not touched: the next catch-up tries again. A job
    whose unit was loaded meanwhile (by a save, or a catch-up of the last login) is not started twice; the journal
    says so, and that unit counts and removes the mark.

    Parameters
    ----------
    decision
        The job to start.
    folder
        The meeting folder.
    kind
        Which job.
    dependencies
        The launches.
    """
    folder_label = _folder_label(folder)
    try:
        if isinstance(decision, LaunchTranscript):
            is_started = dependencies.launch_transcription(decision.recording, decision.language)
        else:
            job = ListeningCopyJob(decision.recording, folder, saved_notice=None)
            is_started = dependencies.launch_listening_copy(job)
    except UnitError as err:  # its text names the unit, not the meeting
        LOGGER.warning("the %s job of %s did not start, and stays due: %s", kind, folder_label, err)
        return
    except OSError as err:  # the job file could not be written; the error's own text would name its path
        LOGGER.warning("the %s job of %s did not start, and stays due: %s", kind, folder_label, err.strerror)
        return
    if is_started:
        LOGGER.info("started the %s job of %s again", kind, folder_label)
    else:
        LOGGER.info("the %s job of %s runs already; it was not started again", kind, folder_label)


def _folder_label(folder: Path) -> str:
    """Return what the journal calls a meeting folder: its start timestamp, never its title."""
    return folder.name[:FOLDER_TIMESTAMP_LENGTH]


def catch_up_command(launcher: Path) -> list[str]:
    """Return the command the catch-up's unit runs: the launcher's hidden command, with no path of a meeting.

    Parameters
    ----------
    launcher
        The ``duotape`` launcher.
    """
    return [str(launcher), CATCH_UP_COMMAND]


def build_catch_up_run_command(launcher: Path, environment: Mapping[str, str]) -> list[str]:
    """Return the ``systemd-run`` argv that starts the catch-up in its unit, for a caller that spawns it itself.

    Parameters
    ----------
    launcher
        The ``duotape`` launcher the unit runs.
    environment
        The caller's environment; the variables a unit is given are passed on.
    """
    return build_systemd_run_command(
        CATCH_UP_UNIT,
        catch_up_command(launcher),
        properties=catch_up_unit_properties(),
        environment=environment,
        description=CATCH_UP_DESCRIPTION,
    )


def start_catch_up_unit(
    launcher: Path,
    environment: Mapping[str, str],
    *,
    start_unit: UnitStarter = start_transient_unit,
    is_unit_loaded: Callable[[str], bool] = is_unit_loaded,
) -> None:
    """Start the catch-up in its unit and return once systemd has started it; one that runs already does the work.

    Parameters
    ----------
    launcher
        The ``duotape`` launcher the unit runs.
    environment
        The variables the unit is given.
    start_unit
        Starts a transient unit; replaced in tests.
    is_unit_loaded
        Whether systemd holds a unit, asked after a refusal; replaced in tests.

    Raises
    ------
    UnitError
        If systemd refuses the unit and no catch-up runs.
    OSError
        If ``systemd-run`` cannot run.
    """
    try:
        start_unit(
            CATCH_UP_UNIT,
            catch_up_command(launcher),
            properties=catch_up_unit_properties(),
            environment=environment,
            description=CATCH_UP_DESCRIPTION,
        )
    except UnitError:
        if is_refused_unit_running(CATCH_UP_UNIT, is_unit_loaded):
            LOGGER.info("%s already runs; it does the work", CATCH_UP_UNIT)
            return
        raise


def is_transcriber_ready(settings: Settings, language: str) -> bool:
    """Return whether whisper.cpp and the model for ``language`` are in place.

    Parameters
    ----------
    settings
        Where whisper.cpp and its models are.
    language
        The spoken language.
    """
    return not missing_transcriber_files(settings.transcriber, language)


def production_catch_up_dependencies(
    paths: RuntimePaths,
    launcher: Path,
    environment: Mapping[str, str],
    *,
    load_settings: Callable[[], Settings],
    read_session_state: Callable[[], str],
    start_unit: UnitStarter = start_transient_unit,
    is_unit_loaded: Callable[[str], bool] = is_unit_loaded,
) -> CatchUpDependencies:
    """Build the real dependencies: systemd, the recordings folder and the job units.

    Parameters
    ----------
    paths
        The runtime folder the jobs' files go into.
    launcher
        The ``duotape`` launcher the jobs' units run.
    environment
        The variables the jobs' units are given.
    load_settings
        Loads the config.
    read_session_state
        Returns the session unit's ActiveState.
    start_unit
        Starts a transient unit; replaced in tests.
    is_unit_loaded
        Whether systemd holds a unit; replaced in tests.
    """

    def is_job_running(kind: DueKind, folder: Path) -> bool:
        """Return whether the unit of a kind of job for ``folder`` is loaded, by the name its launch gives it."""
        return is_unit_loaded(job_unit_name(JOB_UNIT_PREFIXES[kind], folder))

    def launch_transcription(recording: Path, language: str) -> bool:
        """Start the transcription unit of ``recording``, as a save does; return whether it started one."""
        return launch_transcription_unit(
            recording,
            language,
            paths=paths,
            launcher=launcher,
            environment=environment,
            start_unit=start_unit,
            is_unit_loaded=is_unit_loaded,
        )

    def launch_listening_copy(job: ListeningCopyJob) -> bool:
        """Start the listening-copy unit of ``job``, as a save does; return whether it started one."""
        return launch_listening_copy_unit(
            job,
            paths=paths,
            launcher=launcher,
            environment=environment,
            start_unit=start_unit,
            is_unit_loaded=is_unit_loaded,
        )

    return CatchUpDependencies(
        load_settings=load_settings,
        read_session_state=read_session_state,
        is_shutting_down=is_shutting_down,
        list_meeting_folders=list_meeting_folders,
        is_job_running=is_job_running,
        is_transcriber_ready=is_transcriber_ready,
        launch_transcription=launch_transcription,
        launch_listening_copy=launch_listening_copy,
        remove_leftover_work_folders=remove_leftover_work_folders,
        sleep=time.sleep,
        monotonic_clock=time.monotonic,
    )
