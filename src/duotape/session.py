"""The session supervisor: one process per recording, run as the ``duotape-session`` systemd user unit.

It starts the audio recorder (and OBS for video), shows the tray icon and notifications, watches the recording's
health and the end of the call, and on SIGINT (every stop path ends in one) finishes the files in order. Every side
effect goes through ``SessionDependencies`` so the sequences can be tested without devices, OBS or a desktop.
"""

from __future__ import annotations

import logging
import os
import signal
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, TypeVar

from duotape.audio_devices import DeviceResolutionError, ResolvedDevices, is_call_in_progress, resolve_devices
from duotape.audio_recorder import (
    CLEAN_EXIT_CODES,
    ME_TRACK,
    THEM_TRACK,
    AudioRecorder,
    AudioRecorderError,
    AudioRecordingPlan,
    count_audio_streams,
)
from duotape.button_notice import ButtonNotice
from duotape.call_guard import CallEndGuard, GuardAction, describe_unanswered_soft_cap
from duotape.catch_up import start_catch_up_unit
from duotape.config import AUDIO_MODE, SECONDS_PER_MINUTE, VIDEO_MODE, Settings
from duotape.discard import (
    DISCARD_ACTION,
    DISCARD_QUESTION_ACTIONS,
    DISCARD_QUESTION_SUMMARY,
    DISCARDING_ANSWER,
    DISCARDING_BODY,
    DISCARDING_STATUS,
    DISCARDING_TOOLTIP,
    KEEP_RECORDING_ACTION,
    NOT_THAT_RECORDING_ANSWER,
    TOO_LATE_ANSWER,
    DiscardOutcome,
    delete_recording_files,
    discard_end_notice,
    discard_question_body,
    items_moved_during_the_recording,
)
from duotape.due_work import DueKind, DueMark, write_due_mark
from duotape.file_manager import open_folder
from duotape.fs_utils import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE, PRIVATE_UMASK, is_private
from duotape.glib_signals import add_unix_signal_source
from duotape.level_meter import SilenceTracker, TwoTrackStallTracker, latest_level_dbfs, levels_file_size
from duotape.listening_copy_job import NO_LISTENING_COPY_SUMMARY, ListeningCopyJob, launch_listening_copy_unit
from duotape.notifications import Urgency
from duotape.obs_backend import (
    LEFTOVER_OBS_STILL_OPEN,
    OBS_EXIT_TIMEOUT_S,
    OBS_READY_TIMEOUT_S,
    OBS_STATE_STALE_AFTER_S,
    OBS_WINDOW_SETTLE_S,
    ObsBackend,
    ObsRefusedError,
    ObsUnavailableError,
)
from duotape.obs_stop import (
    OBS_MAY_BE_RECORDING_PROBLEM,
    OBS_STILL_OPEN_PROBLEM,
    GivenUpObs,
    VideoToDiscard,
    close_a_given_up_obs,
    find_the_video_of_a_given_up_obs,
    has_obs_confirmed_the_stop,
    is_a_recording_started_by_hand,
    no_video_file_problem,
    stop_obs_for_a_discard,
    video_not_moved_problem,
)
from duotape.package_data import (
    ICON_APP,
    ICON_IDLE,
    ICON_RECORDING,
    ICON_RECORDING_WARNING,
    ICON_WARNING,
    ICON_WORKING,
    ICONS_DIR,
)
from duotape.pipewire_graph import PipeWireError, PipeWireGraph, foreign_streams, read_graph
from duotape.preflight import MIN_FREE_SPACE_AUDIO_GB, MIN_FREE_SPACE_VIDEO_GB, free_space_gb, missing_tools
from duotape.recording_folder import (
    AUDIO_SUFFIX,
    RECORDER_LOG_NAME,
    RecordingFolderError,
    are_on_one_filesystem,
    create_recording_folder,
    move_video_into_meeting_folder,
    recording_file,
    rename_video_into_meeting_folder,
)
from duotape.runtime_paths import RuntimePaths
from duotape.session_control import serve_session_control
from duotape.session_state import (
    CANCELLED_BODY,
    CANCELLED_SUMMARY,
    START_FAILED_SUMMARY,
    SessionPhase,
    SessionStatus,
    consume_stop_request,
    describe_mode,
    describe_recording,
    request_stop_without_transcription,
    write_status,
)
from duotape.systemd_units import SESSION_UNIT, UnitError, is_shutting_down, stop_unit
from duotape.transcription import format_timestamp, missing_transcriber_files
from duotape.transcription_job import launch_transcription_unit
from duotape.tray_menu import (
    DISCARD_ITEM_ID,
    OPEN_FOLDER_ITEM_ID,
    STOP_AND_SAVE_ITEM_ID,
    STOP_AND_SAVE_LABEL,
    STOP_WITHOUT_TRANSCRIPT_ITEM_ID,
    recording_menu,
    stopping_menu,
)
from duotape.tray_protocol import SESSION_ITEM_ID
from duotape.watchdog import (
    WARNINGS_OF_LOST_MATERIAL,
    DeviceDescriptions,
    HealthInputs,
    WarningLatch,
    assess_health,
    describe_warning,
)
from duotape.wireplumber import (
    WirePlumberVersion,
    far_side_risk_message,
    keeps_the_far_side_across_the_switch,
    read_wireplumber_version,
)

LOGGER = logging.getLogger(__name__)
StopStepResult = TypeVar("StopStepResult")
HEARTBEAT_INTERVAL_S = 2
WATCHDOG_INTERVAL_S = 5
RECORDER_EXIT_TIMEOUT_S = 15
RECORDER_POLL_INTERVAL_S = 0.1
# An ffmpeg that cannot open a device exits within a moment; the start waits this long to see that it has not.
RECORDER_SETTLE_S = 1.0
# How long a health check that finds the recorder gone serves pending events, to see whether a stop explains it.
STOP_SIGNAL_SETTLE_S = 0.2
# The line in "Saved" that says a transcript will be made once the call has ended.
TRANSCRIPT_FOLLOWS_NOTE = "The transcript follows once the call has ended."
# The line in "Saved" that says why no transcript follows, when whisper.cpp is missing.
TRANSCRIBER_NOT_SET_UP_NOTE = "No transcript: whisper.cpp is not set up (see duotape doctor)"
# How many health checks in a row must find nothing recording before the session stops itself. A dead ffmpeg is
# final, so audio-only needs one. Whether OBS records is read from its last report, and one stale report (the first
# check after a resume from suspend, say) must not end a live video.
NOTHING_RECORDED_CHECKS_AUDIO_ONLY = 1
NOTHING_RECORDED_CHECKS_WITH_VIDEO = 2
# How often a long wait stops to answer pending events (tray and notification calls).
EVENT_PUMP_INTERVAL_S = 0.05
EXPECTED_AUDIO_STREAMS = 2
RECORDING_NOTIFICATION_KEY = "recording"
GUARD_NOTIFICATION_KEY = "guard"
DISCARD_QUESTION_NOTIFICATION_KEY = "discard-question"
LISTENING_COPY_NOTIFICATION_KEY = "listening-copy"
LISTENING_COPY_UNKNOWN_REASON = "the job could not be prepared"
SESSION_LOG_HINT = f"see 'journalctl --user -u {SESSION_UNIT}'"
# Path-free: an unexpected error's own text may name the meeting's files; the journal gets the traceback.
LISTENING_COPY_UNEXPECTED_REASON = f"an unexpected error stopped it; {SESSION_LOG_HINT}"
# The recordings folder is on a filesystem without Unix permissions, such as a FAT or exFAT drive.
FOLDER_NOT_PRIVATE_NOTE = (
    "The meeting folder could not be made private: other users of this computer may read it. Its drive has no Unix "
    "permissions (FAT, exFAT, a network share?)."
)
NOTHING_RECORDED_PROBLEM = "duotape stopped the session by itself: nothing was being recorded any more."
STOP_ACTION = "stop"
KEEP_ACTION = "keep"
# What the tray and the notification say while a stop that keeps the recording finishes its files.
SAVING_STATUS = "Saving…"
SAVING_TOOLTIP = "duotape: saving…"
SAVING_BODY = "Finishing the recording files."
# Shown while OBS starts; the audio is already recording by then.
VIDEO_STARTING_SUMMARY = "Starting the video…"
# The longest a video start waits: closing the OBS an earlier session left open, then OBS getting ready.
OBS_START_NOTICE_SECONDS = round(OBS_WINDOW_SETTLE_S + OBS_EXIT_TIMEOUT_S + OBS_READY_TIMEOUT_S)
# During a video session OBS is duotape's own and captures the microphone too; it is not "a call".
OBS_APPLICATION_NAME = "OBS"
# systemd sets this in every unit it runs; its presence means the unit's stop signal reaches all our processes.
SYSTEMD_INVOCATION_VARIABLE = "INVOCATION_ID"


class SessionStartError(RuntimeError):
    """Raised when a recording cannot start; the message is shown to the user."""


class SessionCancelledError(SessionStartError):
    """Raised when a stop request arrives before the recording has begun (by ffmpeg's first second): nothing is kept."""


@dataclass(frozen=True)
class SessionRequest:
    """What was asked for this recording.

    Attributes
    ----------
    mode
        ``"video"`` or ``"audio"``.
    language
        The spoken language for the transcript.
    title
        Used in the folder name.
    transcribe
        Whether to transcribe after the recording.
    """

    mode: str
    language: str
    title: str
    transcribe: bool


@dataclass
class SessionDependencies:
    """Every side effect the supervisor performs, injectable for tests.

    Attributes
    ----------
    read_graph
        Snapshots the PipeWire graph.
    make_recorder
        Builds the audio recorder for a plan and a log file.
    make_obs_backend
        Builds the OBS backend, given the sleep its waits use.
    notifier
        Shows and closes notifications.
    make_tray
        Builds the tray icon, given the menu callback, one for when the tray host goes
        away (``on_host_lost``) and one for when it returns (``on_host_returned``).
    launch_transcription
        Starts the transcription job for a recording and language.
    launch_listening_copy
        Starts the listening-copy unit for a saved recording: it writes the listening copy (a small mono Opus file)
        when there are two tracks, then shows "Saved" again with its buttons.
    mark_work_due
        Writes a mark in a meeting folder (the first argument) that a job's work is due there
        (``due_work.write_due_mark``); the job removes it once its output is written or its failure reported.
    is_shutting_down
        Whether the system or the user's systemd manager is stopping (``systemd_units.is_shutting_down``), when a
        job started now would be killed within seconds.
    start_catch_up
        Starts the catch-up of missed work in its own unit (``catch_up.start_catch_up_unit``): it starts again the
        jobs an earlier logout, power-off or crash cut short.
    request_stop
        Asks for the session to stop (every stop path goes through this).
    open_folder
        Opens a folder in the file manager, outside the session's unit, so a recording's stop does not close it.
    probe_audio_stream_count
        Counts a file's audio streams.
    check_missing_tools
        Lists required tools that are missing.
    free_space_gb
        Free space of the filesystem a folder lives on.
    now, monotonic, sleep
        Wall clock, monotonic clock, and sleep.
    read_wireplumber_version
        Returns the installed WirePlumber's version, or None when it cannot be read.
    is_transcriber_ready
        Whether whisper.cpp and the models for a spoken language (the argument) are all in place.
    serve_control
        Serves the session's control on D-Bus (what ``duotape discard`` calls), given the handler of a discard
        request; returns an object whose ``close()`` stops serving.
    recorder_gets_stop_signal
        Whether the stop signal also reaches the audio recorder (true under systemd, which signals every process
        of the unit). ffmpeg must get exactly one SIGINT: a second one makes it abandon the end of its file.
    invocation_id
        The session unit's invocation ID, which names this recording to ``duotape discard``; empty outside systemd.
    """

    read_graph: Callable[[], PipeWireGraph]
    make_recorder: Callable[[AudioRecordingPlan, Path], Any]
    make_obs_backend: Callable[[Callable[[float], None]], Any]
    notifier: Any
    make_tray: Callable[[Callable[[int], None], Callable[[], None], Callable[[], None]], Any]
    launch_transcription: Callable[[Path, str], None]
    launch_listening_copy: Callable[[ListeningCopyJob], None]
    mark_work_due: Callable[[Path, DueKind, DueMark], None]
    is_shutting_down: Callable[[], bool]
    start_catch_up: Callable[[], None]
    request_stop: Callable[[], None]
    open_folder: Callable[[Path], None]
    probe_audio_stream_count: Callable[[Path], int]
    check_missing_tools: Callable[[], list[str]]
    free_space_gb: Callable[[Path], int]
    now: Callable[[], datetime]
    monotonic: Callable[[], float]
    sleep: Callable[[float], None]
    read_wireplumber_version: Callable[[], WirePlumberVersion | None]
    is_transcriber_ready: Callable[[str], bool]
    serve_control: Callable[[Callable[[str], str]], Any]
    recorder_gets_stop_signal: bool = False
    invocation_id: str = ""


class SessionSupervisor:
    """Runs one recording from start to saved files.

    Parameters
    ----------
    request
        What was asked for this recording.
    settings
        duotape's settings.
    paths
        The runtime files.
    dependencies
        The side effects (see ``SessionDependencies``).
    """

    def __init__(
        self, request: SessionRequest, settings: Settings, paths: RuntimePaths, dependencies: SessionDependencies
    ) -> None:
        self._request = request
        self._settings = settings
        self._paths = paths
        self._dependencies = dependencies
        self._folder: Path | None = None
        self._devices: ResolvedDevices | None = None
        self._recorder: Any = None
        self._obs: Any = None
        # Whether OBS was asked to record is kept in the status (``is_obs_asked_to_record``), where a crash leaves it.
        # An OBS asked to record, then given up and closed by the start: the end still looks for its video, which a
        # discard deletes or names and a save collects.
        self._given_up_obs: GivenUpObs | None = None
        self._is_video_active = False
        # True from the "Starting the video…" notice until the video start returns: a lost tray brings the notice back.
        self._is_video_starting = False
        # True while the start waits for OBS (its launch and load, or closing one an earlier session left open):
        # the polls of those waits show a stop that has only set the flag.
        self._is_waiting_for_obs = False
        self._tray: Any = None
        self._is_tray_shown = False
        self._status: SessionStatus | None = None
        self._started_at_s = 0.0
        self._has_stopped = False
        # Set by `_check_audio_file`: the listening copy needs both tracks.
        self._has_both_audio_tracks = False
        self._is_stop_requested = False
        # The clock at the first stop request: "Saved" counts the recording up to it, not the save after it.
        self._stop_requested_at_s: float | None = None
        # True once the stopping state ("Saving…", or "Discarding…") is up: the click, the start and the stop sequence
        # may each ask for it.
        self._is_stopping_state_shown = False
        self._is_guard_prompt_shown = False
        # Whether the notification server shows buttons, asked once when the tray is made: the discard's question needs
        # them, so without them the menu offers no discard.
        self._can_discard = False
        self._is_discard_question_shown = False
        # What answers `duotape discard`: served once the status exists, until the session ends.
        self._session_control: Any = None
        self._video_note = ""
        self._far_side_warning = ""
        # False on a FAT or exFAT drive, or a share, where the meeting folder keeps the permissions it is shown with.
        self._is_folder_private = True
        self._video_file: Path | None = None
        self._stop_problems: list[str] = []
        self._silence_tracker = SilenceTracker()
        self._track_stall_tracker = TwoTrackStallTracker()
        self._checks_that_found_nothing_recording = 0
        self._warning_latch = WarningLatch()
        self._guard = CallEndGuard(
            settings.call_end_grace_s,
            settings.call_end_auto_stop_s,
            settings.soft_cap_s,
            soft_cap_auto_stop=settings.soft_cap_auto_stop,
        )

    # --- start ------------------------------------------------------------------------------------------------

    def start(self) -> None:
        """Run the start sequence: preflight, folder, devices, audio, tray, video, notification.

        A stop requested after the audio recorder's first second keeps the audio, and the video is not started for
        it. Every status write still happens, but once the start has seen the stop, nothing says "Recording": the
        tray and the notification say "Saving…", or "Discarding…" (see ``_show_the_stopping_state``). A discard asked
        for in that first second ends the start as a cancel.

        From the moment the status exists, the session answers ``duotape discard`` (see ``on_discard_request``).

        Raises
        ------
        SessionStartError
            If no audio can be recorded (a video problem only falls back to audio-only).
        """
        dependencies = self._dependencies
        self._raise_if_stopped_before_recording()
        # A "stop without transcript" left behind by a session that crashed must not apply to this one.
        self._paths.stop_request_file.unlink(missing_ok=True)
        absent_tools = dependencies.check_missing_tools()
        if absent_tools:
            raise SessionStartError(f"missing tools: {', '.join(absent_tools)}")
        available_gb = dependencies.free_space_gb(self._settings.recordings_dir)
        if available_gb < MIN_FREE_SPACE_AUDIO_GB:
            raise SessionStartError(f"only {available_gb} GB free in {self._settings.recordings_dir}")
        wants_video = self._request.mode == VIDEO_MODE
        video_note = ""
        if wants_video and available_gb < MIN_FREE_SPACE_VIDEO_GB:
            video_note = f"only {available_gb} GB free; video needs {MIN_FREE_SPACE_VIDEO_GB} GB"
        folder = self._create_folder()
        started_at = dependencies.now().isoformat(timespec="seconds")
        self._status = SessionStatus(SessionPhase.STARTING, AUDIO_MODE, started_at, str(folder))
        self._write_status()
        # The stop, a cancelled start and a failed one stop serving it (`_stop_serving_the_session_control`).
        self._session_control = dependencies.serve_control(self.on_discard_request)
        devices = self._resolve_devices()
        self._show_devices_in_status(devices)
        speaker_monitor = f"{devices.speaker.name}.monitor"
        self._raise_if_stopped_before_recording()
        self._start_audio(folder, speaker_monitor, devices.microphone.name)
        self._raise_if_stopped_while_the_recorder_settled(folder)
        # The room is being recorded from here on, so its visible sign goes up now, not after OBS's slow start.
        self._show_tray()
        # A later stop during the start (a second key press while OBS loads) only sets a flag: the audio recorded so
        # far is kept, and the video is not started for it.
        is_video_attempted = wants_video and not video_note and not self._is_stop_requested
        if is_video_attempted:
            # OBS can take up to 20 s; say so, so a second key press does not stop the session by mistake.
            self._show_video_starting_notice()
            self._is_video_starting = True
            try:
                with self._waiting_for_obs():
                    video_note = self._start_video(speaker_monitor, devices.microphone.name)
            finally:
                self._is_video_starting = False
        if self._is_video_active:
            # Said at once: after a crash, the after-session step collects OBS's video only for a video status.
            self._status.mode = VIDEO_MODE
            self._write_status()
        if not self._is_video_active:
            # A video start can take half a minute before it gives up; the recorder must still be there after it.
            self._require_live_recorder()
        self._status.phase = SessionPhase.RECORDING
        self._status.mode = VIDEO_MODE if self._is_video_active else AUDIO_MODE
        self._status.microphone = devices.microphone.name
        self._status.speaker = devices.speaker.name
        device_descriptions = self._device_descriptions()
        self._status.microphone_description = device_descriptions.microphone
        self._status.speaker_description = device_descriptions.speaker
        self._status.video_note = video_note
        self._video_note = video_note
        # Decided once: a notification shown again later (the tray went away) must not run WirePlumber again.
        self._far_side_warning = self._far_side_switch_warning(devices)
        self._write_status()
        # The audio has recorded all through OBS's start, so the clock goes on from there rather than from 00:00.
        self._update_tray(elapsed_s=dependencies.monotonic() - self._started_at_s)
        if self._is_stop_requested:
            # The stop's "Saving…" comes next; a "Recording" now would contradict the stop the user just asked for.
            return
        self._notify_recording(devices, video_note)
        if not is_video_attempted:
            self._close_leftover_obs()

    def _close_leftover_obs(self) -> None:
        """Close the OBS an earlier video session left open, as a video start does before it launches OBS.

        That OBS holds a microphone, so the call-end guard would take it for a call for the whole session. It is
        closed once "Recording" is shown: the audio never waits for it, and when there is none, nothing waits.
        A stop that comes while it closes is shown at the close's next poll (see ``_sleep_showing_a_stop``).
        """
        with self._waiting_for_obs():
            is_leftover_closed = self._dependencies.make_obs_backend(self._sleep_showing_a_stop).close_leftover()
        if not is_leftover_closed:
            LOGGER.warning("%s; the call-end guard counts it as a call", LEFTOVER_OBS_STILL_OPEN)

    def _raise_if_stopped_before_recording(self) -> None:
        """End the start when a stop request has arrived and nothing is being recorded yet.

        It is checked before any audio device is touched, and again just before ffmpeg is launched, because resolving
        the devices can take seconds with a headset. An ffmpeg launched after the unit's stop signal was sent would
        never receive it, and would record on until this process gave up waiting for it.

        Raises
        ------
        SessionCancelledError
            If a stop was requested.
        """
        if self._is_stop_requested:
            self._remove_folder_if_empty()
            raise SessionCancelledError("stopped before the recording began")

    def _raise_if_stopped_while_the_recorder_settled(self, folder: Path) -> None:
        """End the start when a stop request arrived in ffmpeg's first second: that is not yet a recording.

        The recorder is stopped, and its file and log are deleted with the folder, so the stop leaves nothing behind.
        A file that cannot be deleted is kept, and the folder with it.

        Parameters
        ----------
        folder
            The meeting folder the recorder writes into.

        Raises
        ------
        SessionCancelledError
            If a stop was requested.
        """
        if not self._is_stop_requested:
            return
        self._end_the_recorder()
        try:
            recording_file(folder, AUDIO_SUFFIX).unlink(missing_ok=True)
            (folder / RECORDER_LOG_NAME).unlink(missing_ok=True)
        except OSError as err:
            LOGGER.warning("could not delete the cancelled recording in %s: %s", folder, err)
        self._remove_folder_if_empty()
        raise SessionCancelledError("stopped in the audio recorder's first second")

    def _create_folder(self) -> Path:
        try:
            folder = create_recording_folder(
                self._settings.recordings_dir, self._request.title, self._dependencies.now()
            )
        except (RecordingFolderError, OSError) as err:
            raise SessionStartError(f"cannot create the recording folder: {err}") from err
        self._folder = folder
        self._is_folder_private = is_private(folder)
        if not self._is_folder_private:
            LOGGER.warning("the meeting folder %s cannot be made private on its filesystem", folder)
        self._started_at_s = self._dependencies.monotonic()
        return folder

    def _resolve_devices(self) -> ResolvedDevices:
        try:
            devices = resolve_devices(self._settings, read_graph=self._dependencies.read_graph)
        except (DeviceResolutionError, PipeWireError) as err:
            self._remove_folder_if_empty()
            raise SessionStartError(str(err)) from err
        self._devices = devices
        return devices

    def _show_devices_in_status(self, devices: ResolvedDevices) -> None:
        """Put the resolved devices in the status file at once, so ``duotape status`` names them while it starts.

        A video start can take up to 20 s with the room already recorded; until the recording phase, the file would
        hold empty device names.

        Parameters
        ----------
        devices
            The microphone and speaker this session records.
        """
        status = self._status
        if status is None:
            return
        device_descriptions = self._device_descriptions()
        status.microphone = devices.microphone.name
        status.speaker = devices.speaker.name
        status.microphone_description = device_descriptions.microphone
        status.speaker_description = device_descriptions.speaker
        self._write_status()

    def _start_audio(self, folder: Path, speaker_monitor: str, microphone_name: str) -> None:
        plan = AudioRecordingPlan(
            output_file=recording_file(folder, AUDIO_SUFFIX),
            speaker_monitor=speaker_monitor,
            microphone=microphone_name,
            their_levels_file=self._paths.levels_file(THEM_TRACK),
            my_levels_file=self._paths.levels_file(ME_TRACK),
        )
        for levels_file in (plan.their_levels_file, plan.my_levels_file):
            levels_file.unlink(missing_ok=True)
        recorder = self._dependencies.make_recorder(plan, folder / RECORDER_LOG_NAME)
        try:
            recorder.start()
        except AudioRecorderError as err:
            self._remove_folder_if_empty()
            raise SessionStartError(str(err)) from err
        self._recorder = recorder
        self._wait_for_the_recorder_to_settle()

    def _wait_for_the_recorder_to_settle(self) -> None:
        """Give ffmpeg a moment, and fail the start if it exits in it; a stop request ends the wait at once.

        Raises
        ------
        SessionStartError
            If the recorder has exited, with ffmpeg's last log lines as the reason.
        """
        deadline_s = self._dependencies.monotonic() + RECORDER_SETTLE_S
        while self._dependencies.monotonic() < deadline_s and not self._is_stop_requested:
            self._require_live_recorder()
            self._dependencies.sleep(RECORDER_POLL_INTERVAL_S)
        self._require_live_recorder()

    def _require_live_recorder(self) -> None:
        """Fail the start if the audio recorder has exited, unless a stop request explains its exit.

        Raises
        ------
        SessionStartError
            If the recorder has exited and no stop was requested.
        """
        # Under systemd a stop signal reaches ffmpeg as well, so after a stop request its exit is the stop working.
        if self._recorder.is_alive() or self._is_stop_requested:
            return
        failure = "the audio recorder exited at once"
        log_tail = self._recorder.log_tail()
        raise SessionStartError(f"{failure}: {log_tail}" if log_tail else failure)

    def _show_tray(self) -> None:
        """Make and show the tray icon, the recording's visible sign, with its first status line.

        It goes up as soon as the audio records, before OBS starts. When no tray host can show it, the notifications
        that follow stay on screen instead. Whether the menu offers the discard is decided here, once: its question
        needs a notification server that shows buttons.
        """
        self._tray = self._dependencies.make_tray(self.on_menu_item, self.on_tray_host_lost, self.on_tray_host_returned)
        self._is_tray_shown = bool(self._tray.show())
        self._can_discard = bool(self._dependencies.notifier.can_show_buttons())
        self._update_tray(elapsed_s=0.0)

    def _show_video_starting_notice(self) -> None:
        """Say that the audio records and OBS is starting; without a tray icon, the notice stays on screen."""
        urgency, actions = self._visible_sign_urgency_and_actions()
        self._dependencies.notifier.show(
            RECORDING_NOTIFICATION_KEY,
            VIDEO_STARTING_SUMMARY,
            f"Audio is already recording. OBS can take up to {OBS_START_NOTICE_SECONDS} seconds.",
            urgency=urgency,
            icon=ICON_RECORDING,
            actions=actions,
            on_action=self.on_notification_action,
        )

    def _start_video(self, desktop_device: str, mic_device: str) -> str:
        """Start OBS recording, unless a stop arrives while OBS loads.

        Parameters
        ----------
        desktop_device
            The speaker's monitor, recorded as OBS's desktop audio.
        mic_device
            The microphone.

        Returns
        -------
        str
            Why video is unavailable, or an empty string (also when a stop gave the video up).
        """
        obs = self._dependencies.make_obs_backend(self._sleep_showing_a_stop)
        # Known from here on, so a start that fails for any reason can still close an OBS it launched: OBS runs in a
        # unit of its own, and nothing else would.
        self._obs = obs
        try:
            obs.launch()
            obs.wait_until_ready()
            if self._is_stop_requested:
                # The stop arrived while OBS was loading: close it again without recording anything. The load's polls
                # have usually shown the stopping state already; this covers an OBS that was ready at its first poll.
                self._show_the_stopping_state()
                self._close_unused_obs()
                return ""
            self._note_whether_obs_was_asked_to_record(True)
            obs.start_recording(desktop_device, mic_device)
        except ObsRefusedError as err:
            # The control script refused without asking OBS to record, so OBS holds nothing of this recording: it is
            # closed as an OBS never asked to record, and its report, which names someone else's recording, is never
            # read for this one.
            self._note_whether_obs_was_asked_to_record(False)
            return self._give_the_video_up(err)
        except ObsUnavailableError as err:
            return self._give_the_video_up(err)
        self._is_video_active = True
        return ""

    def _note_whether_obs_was_asked_to_record(self, is_asked: bool) -> None:
        """Write to the status whether OBS was asked to record: before it is asked, or back once the script refused.

        From the ask on, a video may appear even after the start gives up, while the mode says audio. Written before
        the ask, so that after a crash the after-session step looks at OBS before it calls a discard clean.

        Parameters
        ----------
        is_asked
            True just before OBS is asked to record; False when the control script refused without asking it.
        """
        if self._status is None:
            return
        self._status.is_obs_asked_to_record = is_asked
        self._write_status()

    def _give_the_video_up(self, reason: ObsUnavailableError) -> str:
        """Close the OBS of a video start that failed, and return why the video is unavailable.

        Parameters
        ----------
        reason
            What made the start give the video up.

        Returns
        -------
        str
            Why video is unavailable, as the "Recording" notification and the status say it.
        """
        LOGGER.warning("video unavailable: %s", reason)
        if self._is_stop_requested:
            # The polls have usually shown the stop already; this covers a start that failed before its first one.
            self._show_the_stopping_state()
        self._close_unused_obs()
        return str(reason)

    def _close_unused_obs(self) -> None:
        """Close the OBS of a video start that was given up, and keep only what the end needs to know of it.

        An OBS that was asked to record may have begun after the start stopped waiting for it: it is kept as the
        given-up OBS, with whether it exited and the video its report named just after it was closed, so that the end
        can still find that video: a discard deletes or names it (``_stop_the_discards_video``), and a save collects it
        (``_collect_the_late_video``).

        An OBS never asked to record (a stop came while it loaded, it failed to load, or the control script refused the
        start) recorded nothing of this meeting. One that does not exit still keeps the microphone in use, so the end
        names it, saved or discarded, with ``OBS_STILL_OPEN_PROBLEM``: the next start closes it. It is not named while
        a fresh report says someone records by hand, as when the script refused because OBS was already recording: the
        OBS that refreshes the report may be the user's own, as the after-session step also holds. Only an OBS this
        start launched in duotape's unit is closed here (``ObsBackend.shutdown``); an OBS of the user's own is never
        touched.
        """
        if self._obs is None:
            return
        status = self._status
        if status is not None and status.is_obs_asked_to_record:
            self._given_up_obs = close_a_given_up_obs(self._obs, started_at=status.started_at)
        elif not self._obs.shutdown():
            is_recording_by_hand = is_a_recording_started_by_hand(self._obs.read_state(), self._dependencies.now())
            if not is_recording_by_hand:
                self._stop_problems.append(OBS_STILL_OPEN_PROBLEM)
        self._obs = None

    @contextmanager
    def _waiting_for_obs(self) -> Iterator[None]:
        """Mark the start as waiting for OBS while the block runs, so that the waits' polls show a stop."""
        self._is_waiting_for_obs = True
        try:
            yield
        finally:
            self._is_waiting_for_obs = False

    def _sleep_showing_a_stop(self, seconds: float) -> None:
        """Sleep through one poll of OBS's waits, then show the stopping state if a stop has come.

        A stop by key or ``duotape stop`` only sets a flag, and under systemd it has already reached the audio
        recorder. Without this, the tray would say "Recording" until OBS had loaded, or until the OBS an earlier
        session left open had closed. Only the start's own waits show the stop: a failed start closes OBS through
        the same backend, and its "Recording did not start" must stay on screen.

        Parameters
        ----------
        seconds
            How long to sleep, serving events.
        """
        self._dependencies.sleep(seconds)
        if self._is_stop_requested and self._is_waiting_for_obs:
            self._show_the_stopping_state()

    def _far_side_switch_warning(self, devices: ResolvedDevices) -> str:
        """Return a warning when this recording makes an old WirePlumber switch the far side's headset, else ""."""
        if not devices.recording_switches_the_speakers_headset:
            return ""
        # Read only now: most sessions switch no headset and need no extra process at the start.
        version = self._dependencies.read_wireplumber_version()
        if version is None or keeps_the_far_side_across_the_switch(version):
            return ""
        return far_side_risk_message(version)

    def _notify_recording(self, devices: ResolvedDevices, video_note: str) -> None:
        """Show the "Recording" notification: the mode, the devices, and what the user should know about them.

        The body names the microphone and the speaker. It adds a line for speakers that are not personal, for an old
        WirePlumber whose headset switch can lose the other side, for a meeting folder that cannot be made private,
        for a video that is unavailable, and, without a tray icon, for how to stop.

        Parameters
        ----------
        devices
            The microphone and the speaker being recorded.
        video_note
            Why video is unavailable, or an empty string.
        """
        mode_label = describe_mode(VIDEO_MODE if self._is_video_active else AUDIO_MODE)
        body_lines = [
            f"Mic: {devices.microphone.description or devices.microphone.name}",
            f"Speaker: {devices.speaker.description or devices.speaker.name}",
        ]
        if not devices.speaker_is_personal:
            body_lines.append("Speakers in use: your track will also pick up the other side.")
        if self._far_side_warning:
            body_lines.append(f"{self._far_side_warning}.")
        if not self._is_folder_private:
            body_lines.append(FOLDER_NOT_PRIVATE_NOTE)
        if video_note:
            body_lines.append(f"Video unavailable: {video_note}.")
        if not self._is_tray_shown:
            body_lines.append("Stop with the button here, your duotape key, or 'duotape stop'.")
        urgency, actions = self._visible_sign_urgency_and_actions()
        self._dependencies.notifier.show(
            RECORDING_NOTIFICATION_KEY,
            f"Recording · {mode_label}",
            "\n".join(body_lines),
            urgency=urgency,
            icon=ICON_RECORDING,
            actions=actions,
            on_action=self.on_notification_action,
        )

    def _visible_sign_urgency_and_actions(self) -> tuple[Urgency, tuple[tuple[str, str], ...]]:
        """Return the urgency and buttons of a notification that serves as the session's visible sign.

        With a tray icon, the icon is the visible sign, and the notification may expire. Without one, the notification
        is the sign: it never expires, and it has a stop button. "Saving…" takes only the urgency, since its stop is
        already under way.

        Returns
        -------
        tuple[Urgency, tuple[tuple[str, str], ...]]
            The urgency, and the buttons as ``(action id, label)`` pairs.
        """
        if self._is_tray_shown:
            return Urgency.NORMAL, ()
        return Urgency.CRITICAL, ((STOP_ACTION, STOP_AND_SAVE_LABEL),)

    # --- while recording --------------------------------------------------------------------------------------

    def heartbeat(self) -> None:
        """Tell OBS's control script the supervisor is alive."""
        if self._obs is not None and self._is_video_active and not self._has_stopped:
            self._obs.write_heartbeat()

    def check_health(self, elapsed_s: float | None = None) -> None:
        """Run the watchdog and the forgotten-recording guard once."""
        if self._has_stopped or self._devices is None or self._status is None:
            return
        dependencies = self._dependencies
        elapsed = dependencies.monotonic() - self._started_at_s if elapsed_s is None else elapsed_s
        try:
            graph: PipeWireGraph | None = dependencies.read_graph()
        except PipeWireError as err:
            LOGGER.warning("cannot read the audio graph: %s", err)
            graph = None
        # The recorder's state is read once, and only now: reading the graph is the slow part of this check, so it
        # is where a stop signal is most likely to land. Whatever is decided below is decided on this one reading.
        is_recorder_alive = self._recorder is not None and self._recorder.is_alive()
        if not is_recorder_alive and self._is_a_stop_under_way():
            return
        own_process_ids = {pid for pid in (getattr(self._recorder, "pid", None),) if pid}
        own_app_names = (OBS_APPLICATION_NAME,) if self._is_video_active else ()
        ignored_apps = (*self._settings.ignored_capture_apps, *own_app_names)
        speaker_node = graph.node_by_name(self._devices.speaker.name) if graph else None
        microphone_node = graph.node_by_name(self._devices.microphone.name) if graph else None
        call_in_progress = graph is not None and is_call_in_progress(graph, ignored_apps, own_process_ids)
        sink_streams = graph.streams_playing_to(speaker_node.id) if graph and speaker_node else []
        mic_levels_file = self._paths.levels_file(ME_TRACK)
        mic_level = latest_level_dbfs(mic_levels_file)
        far_side_levels_size = levels_file_size(self._paths.levels_file(THEM_TRACK))
        track_stalls = self._track_stall_tracker.update(
            elapsed, mic_size_bytes=levels_file_size(mic_levels_file), far_side_size_bytes=far_side_levels_size
        )
        video_active = self._is_video_recording() if self._is_video_active else None
        inputs = HealthInputs(
            elapsed_s=elapsed,
            recorder_alive=is_recorder_alive,
            speaker_present=graph is None or speaker_node is not None,
            microphone_present=graph is None or microphone_node is not None,
            mic_silent_for_s=self._silence_tracker.update(elapsed, mic_level),
            call_in_progress=call_in_progress,
            sink_has_app_stream=bool(foreign_streams(sink_streams, ignored_apps, own_process_ids)),
            video_expected=self._is_video_active,
            video_active=video_active,
            mic_stalled_for_s=track_stalls.mic_stalled_for_s,
            far_side_stalled_for_s=track_stalls.far_side_stalled_for_s,
            far_side_growths_since_mic_grew=track_stalls.far_side_growths_since_mic_grew,
            mic_growths_since_far_side_grew=track_stalls.mic_growths_since_far_side_grew,
        )
        self._report_warnings(assess_health(inputs))
        is_recording_nothing = not is_recorder_alive and video_active is not True
        self._checks_that_found_nothing_recording = (
            self._checks_that_found_nothing_recording + 1 if is_recording_nothing else 0
        )
        checks_needed = (
            NOTHING_RECORDED_CHECKS_WITH_VIDEO if self._is_video_active else NOTHING_RECORDED_CHECKS_AUDIO_ONLY
        )
        if self._checks_that_found_nothing_recording >= checks_needed:
            self._stop_a_session_that_records_nothing()
            return
        # Without a graph nobody knows whether the call is still running. Counting that as "the call ended" would,
        # after a few minutes of pw-dump failures, stop a live recording, so the guard is told it is unknown.
        is_call_running = call_in_progress if graph is not None else None
        self._handle_guard(self._guard.observe(elapsed, is_call_running))
        self._update_tray(elapsed)

    def _is_a_stop_under_way(self) -> bool:
        """Return whether a stop request explains a recorder that has just exited.

        The unit's stop signal reaches ffmpeg and this process at the same moment, and a health check may be running
        when it lands. It then finds the recorder gone before this process has handled its own signal. Serving the
        pending events for a moment lets that signal be handled, so a stop is seen as a stop, and is not reported as
        a dead recorder in a session that ended normally.
        """
        if not self._is_stop_requested:
            self._dependencies.sleep(STOP_SIGNAL_SETTLE_S)
        return self._is_stop_requested

    def _stop_a_session_that_records_nothing(self) -> None:
        """Stop the session once neither the audio recorder nor the video is running.

        A session in that state claims a recording that does not exist: its tray icon stays up, and the key would
        "stop" it rather than start a new one. Stopping it saves what was recorded and tells the truth about the
        rest. While the video still records, with its own audio tracks, the session stays up and only warns.
        """
        if self._is_stop_requested:
            return
        LOGGER.error("neither the audio recorder nor the video is running; stopping the session")
        self._stop_problems.append(NOTHING_RECORDED_PROBLEM)
        self._request_stop()

    def _device_descriptions(self) -> DeviceDescriptions:
        """Return how the recorded devices are named: their PipeWire descriptions, or their node names.

        Reads nothing: the descriptions were resolved from the graph when the session started, and are kept in
        ``self._devices``. Empty names before the devices are resolved.
        """
        if self._devices is None:
            return DeviceDescriptions(microphone="", speaker="")
        microphone, speaker = self._devices.microphone, self._devices.speaker
        return DeviceDescriptions(
            microphone=microphone.description or microphone.name, speaker=speaker.description or speaker.name
        )

    def _report_warnings(self, current_warnings: set) -> None:
        if self._devices is None or self._status is None:
            return
        new_warnings, cleared_warnings = self._warning_latch.update(current_warnings)
        device_descriptions = self._device_descriptions()
        for warning in sorted(new_warnings):
            summary, body = describe_warning(warning, device_descriptions)
            self._dependencies.notifier.show(
                f"warning:{warning}",
                summary,
                body,
                urgency=Urgency.CRITICAL,
                icon=ICON_RECORDING_WARNING,
                actions=((STOP_ACTION, STOP_AND_SAVE_LABEL),),
                on_action=self.on_notification_action,
            )
        for warning in cleared_warnings:
            self._dependencies.notifier.close(f"warning:{warning}")
        if new_warnings or cleared_warnings:
            self._status.warnings = sorted(str(warning) for warning in self._warning_latch.active)
            self._write_status()

    def _handle_guard(self, action: GuardAction) -> None:
        notifier = self._dependencies.notifier
        auto_stop_minutes = self._settings.call_end_auto_stop_s // SECONDS_PER_MINUTE
        prompt_body = f"It stops by itself in {auto_stop_minutes} min unless you keep it going."
        prompt_actions = ((STOP_ACTION, "Stop now"), (KEEP_ACTION, "Keep recording"))
        if action is GuardAction.PROMPT_CALL_ENDED:
            summary = "The call seems over — still recording"
        elif action is GuardAction.PROMPT_SOFT_CAP:
            summary = "Still recording after a long time"
            soft_cap_minutes = self._settings.soft_cap_s // SECONDS_PER_MINUTE
            prompt_body = describe_unanswered_soft_cap(
                self._settings.soft_cap_auto_stop, auto_stop_minutes, soft_cap_minutes
            )
        elif action is GuardAction.PROMPT_WITHDRAWN:
            notifier.close(GUARD_NOTIFICATION_KEY)
            self._is_guard_prompt_shown = False
            return
        elif action is GuardAction.AUTO_STOP:
            notifier.show(
                GUARD_NOTIFICATION_KEY,
                "Stopping the recording",
                "Nobody answered.",
                urgency=Urgency.NORMAL,
                icon=ICON_WORKING,
            )
            self._request_stop()
            return
        else:
            return
        self._is_guard_prompt_shown = True
        notifier.show(
            GUARD_NOTIFICATION_KEY,
            summary,
            prompt_body,
            urgency=Urgency.CRITICAL,
            icon=ICON_RECORDING_WARNING,
            actions=prompt_actions,
            on_action=self.on_notification_action,
        )

    def _update_tray(self, elapsed_s: float) -> None:
        """Show the time recorded and the mode in the tray, until a stop is requested.

        After a stop request the tray shows the stopping state, and a redraw would say "Recording" again.

        Parameters
        ----------
        elapsed_s
            The time since the recording began.
        """
        if not self._is_tray_shown or self._status is None or self._is_stop_requested:
            return
        icon_name = ICON_RECORDING_WARNING if self._warning_latch.active else ICON_RECORDING
        status_line = describe_recording(elapsed_s, self._status.mode)
        device_descriptions = self._device_descriptions()
        warning_lines = [
            describe_warning(warning, device_descriptions)[0] for warning in sorted(self._warning_latch.active)
        ]
        menu = recording_menu(status_line, warning_lines, can_discard=self._can_discard)
        self._tray.set_state(icon_name, f"duotape: {status_line}", menu)

    def _hide_tray(self) -> None:
        """Remove the tray icon, and stop watching for the tray, whenever one was made.

        A tray that went away is still hidden, so it cannot come back after the stop. A late return finds no tray.
        """
        if self._tray is None:
            return
        self._tray.hide()
        self._tray = None
        self._is_tray_shown = False

    def on_menu_item(self, item_id: int) -> None:
        """Handle a tray menu click; the stop items and the discard do nothing once a stop has begun."""
        is_stop_item = item_id in (STOP_AND_SAVE_ITEM_ID, STOP_WITHOUT_TRANSCRIPT_ITEM_ID)
        if is_stop_item and self._is_stop_requested:
            return
        if item_id == STOP_AND_SAVE_ITEM_ID:
            self._request_stop()
        elif item_id == STOP_WITHOUT_TRANSCRIPT_ITEM_ID:
            request_stop_without_transcription(self._paths)
            self._request_stop()
        elif item_id == OPEN_FOLDER_ITEM_ID:
            self._dependencies.open_folder(self._folder or self._settings.recordings_dir)
        elif item_id == DISCARD_ITEM_ID:
            self._ask_whether_to_discard()

    def on_notification_action(self, action_id: str) -> None:
        """Handle a notification button."""
        if action_id == STOP_ACTION:
            self._request_stop()
        elif action_id == KEEP_ACTION:
            elapsed = self._dependencies.monotonic() - self._started_at_s
            self._guard.keep_recording(elapsed)
            self._dependencies.notifier.close(GUARD_NOTIFICATION_KEY)
            self._is_guard_prompt_shown = False

    def _request_stop(self) -> None:
        """Ask for the session to stop, and show at once that the recording is being saved (or discarded).

        The stop sequence runs only after the start, which during a video start means once OBS has loaded and closed
        again. Under systemd the unit's stop signal reaches the audio recorder at once, so from here on the tray and
        the notification say "Saving…" (or "Discarding…"), not "Recording", and the discard question closes. The stop
        is asked for first, so a notification server that hangs or fails cannot hold it up.
        """
        self._is_stop_requested = True
        self._note_the_stop_time()
        self._dependencies.request_stop()
        if self._status is not None and not self._has_stopped:
            self._show_the_stopping_state()

    def on_tray_host_lost(self) -> None:
        """Fall back to a notification as the visible sign when the tray host disappears mid-session.

        It is the sticky "Recording" with a stop button. While OBS starts, it is the sticky "Starting the video…"
        instead: "Recording" is said only once the start is done. After a stop request, it is "Saving…" (or
        "Discarding…"), sticky now that no tray is beside it, until the end state replaces it.
        """
        if not self._is_tray_shown or self._has_stopped or self._devices is None:
            return
        self._is_tray_shown = False
        if self._is_stop_requested:
            # Shown again even after the stopping state: with the tray gone, the notice must now stay on screen.
            self._show_the_stopping_notice()
            self._is_stopping_state_shown = True
            return
        if self._is_video_starting:
            self._show_video_starting_notice()
            return
        self._notify_recording(self._devices, self._video_note)

    def on_tray_host_returned(self) -> None:
        """Draw the current state again when the tray comes back, and close the notice that stood in for it.

        The tray shows the last state it was given, which is stale, until the next tick. It does
        nothing before the tray is made, or after ``_hide_tray``, so a late return never brings an icon back.
        """
        if self._tray is None:
            return
        self._is_tray_shown = True
        if self._is_stop_requested:
            self._draw_the_stopping_state()
            self._show_the_stopping_notice()
            self._is_stopping_state_shown = True
        elif self._is_video_starting:
            # A tray that was absent at the start holds a red icon and an empty menu until it is drawn.
            self._update_tray(elapsed_s=self._dependencies.monotonic() - self._started_at_s)
            self._show_video_starting_notice()
        else:
            self._update_tray(elapsed_s=self._dependencies.monotonic() - self._started_at_s)
            self._dependencies.notifier.close(RECORDING_NOTIFICATION_KEY)

    def _is_video_recording(self) -> bool:
        """Return whether OBS reports recording, in a report fresh enough to trust (a dead OBS writes nothing)."""
        state = self._obs.read_state() if self._obs is not None else None
        if state is None:
            return False
        state_age_s = self._dependencies.now().timestamp() - state.written_at
        return state.recording and state_age_s <= OBS_STATE_STALE_AFTER_S

    def run_timer_tick(self, tick: Callable[[], None]) -> bool:
        """Run one timer tick; log any error and keep the timer alive (a raise would silently remove it)."""
        try:
            tick()
        except Exception:  # noqa: BLE001  (fault isolation: the watchdog and heartbeat must outlive any one bad tick)
            LOGGER.exception("a %s tick failed; it runs again on the next interval", getattr(tick, "__name__", "timer"))
        return True

    # --- discard ----------------------------------------------------------------------------------------------

    def on_discard_request(self, invocation_id: str) -> str:
        """Answer ``duotape discard``: discard this recording, unless it is not the one asked about or it is too late.

        Parameters
        ----------
        invocation_id
            The session unit's invocation ID, which ``duotape discard`` read before it asked its question. Empty
            outside systemd, where it matches a supervisor that runs outside systemd too.

        Returns
        -------
        str
            ``DISCARDING_ANSWER`` when the discard began (or already had), ``NOT_THAT_RECORDING_ANSWER`` when the
            question was about another recording, and ``TOO_LATE_ANSWER`` once a stop that keeps the recording has
            begun, or the start has ended.
        """
        if invocation_id != self._dependencies.invocation_id:
            return NOT_THAT_RECORDING_ANSWER
        if self._is_discarding:
            return DISCARDING_ANSWER  # asked again while the discard is under way
        has_discard_begun = self._begin_the_discard()
        return DISCARDING_ANSWER if has_discard_begun else TOO_LATE_ANSWER

    def on_discard_question_action(self, action_id: str) -> None:
        """Handle a button of the discard question: "Discard" discards unless a stop has begun; "Keep recording" closes.

        The question has a handler of its own: its "Keep recording" has the guard prompt's action id, and must not
        answer the guard.

        Parameters
        ----------
        action_id
            ``DISCARD_ACTION`` or ``KEEP_RECORDING_ACTION``.
        """
        if action_id == DISCARD_ACTION:
            self._begin_the_discard()
        elif action_id == KEEP_RECORDING_ACTION:
            self._close_discard_question()

    @property
    def _is_discarding(self) -> bool:
        """Whether a confirmed discard is under way (it is in the status before the stop is asked for)."""
        return self._status is not None and self._status.is_discard_requested

    def _can_still_be_discarded(self) -> bool:
        """Return whether a discard can begin: the recording is starting or recording, and no stop has begun."""
        if self._status is None or self._is_stop_requested or self._has_stopped:
            return False
        return self._status.phase in (SessionPhase.STARTING, SessionPhase.RECORDING)

    def _ask_whether_to_discard(self) -> None:
        """Ask whether to discard the recording, in a critical notification with two buttons; not once a stop began.

        The question never expires and has no default action, so closing it, ignoring it or clicking its body keeps
        recording. It shows no running time, which would go stale while it waits.
        """
        status = self._status
        if status is None or not self._can_still_be_discarded():
            return
        # The question must not name less than is deleted: while OBS starts, the video may begin before the answer.
        # It must not name more either: a given-up OBS's video is deleted only when OBS named it as it exited.
        given_up_obs = self._given_up_obs
        has_a_given_up_video_to_delete = given_up_obs is not None and given_up_obs.has_a_video_to_delete
        has_video = self._is_video_active or self._is_video_starting or has_a_given_up_video_to_delete
        self._dependencies.notifier.show(
            DISCARD_QUESTION_NOTIFICATION_KEY,
            DISCARD_QUESTION_SUMMARY,
            discard_question_body(status.started_at, has_video),
            urgency=Urgency.CRITICAL,
            icon=ICON_RECORDING_WARNING,
            actions=DISCARD_QUESTION_ACTIONS,
            on_action=self.on_discard_question_action,
        )
        self._is_discard_question_shown = True

    def _begin_the_discard(self) -> bool:
        """Mark the recording as discarded in the status, then ask for the stop; nothing once a stop has begun.

        The mark is written before the stop is asked for, so that after a crash the after-session step finishes the
        discard instead of keeping the files. A status that cannot be written raises before anything is marked, and
        the recording goes on: a mark held only in memory would turn a later stop by key into a discard.

        Returns
        -------
        bool
            Whether the discard began.
        """
        status = self._status
        if status is None or not self._can_still_be_discarded():
            return False
        discarded_status = replace(status, is_discard_requested=True)
        write_status(self._paths.status_file, discarded_status)
        self._status = discarded_status
        self._request_stop()
        return True

    def _close_discard_question(self) -> None:
        """Close the discard question when it is on screen."""
        if not self._is_discard_question_shown:
            return
        self._is_discard_question_shown = False
        self._dependencies.notifier.close(DISCARD_QUESTION_NOTIFICATION_KEY)

    def _stop_serving_the_session_control(self) -> None:
        """Stop answering ``duotape discard``: the recording has ended, or never began."""
        if self._session_control is None:
            return
        self._session_control.close()
        self._session_control = None

    # --- stop -------------------------------------------------------------------------------------------------

    def stop(self) -> None:
        """Run the stop sequence and say truthfully how it ended. Safe to call twice.

        The steps are the video, the audio recorder and the files. The end state is then written and announced:
        saved, saved with problems (each named), or failed when nothing was saved. The listening copy and the
        transcript to be made are then marked due in the meeting folder. Then the listening-copy unit starts (it
        makes the copy when both tracks were saved, and shows "Saved" again with its buttons), then the
        transcription. Last, once the tray is hidden, the catch-up of missed work starts, which waits for this unit
        to end. Neither job nor the catch-up starts while the system or the user manager stops: the marks keep the
        work due for the next start.

        A confirmed discard was known before the stop began: it stops the same recorders, then deletes the recording's
        files instead (see ``_finish_the_discard``). A start that fails after a confirmed discard ends here too
        (``_end_a_failed_start``).
        """
        if self._has_stopped or self._status is None:
            return
        self._has_stopped = True
        self._note_the_stop_time()
        notifier = self._dependencies.notifier
        self._status.phase = SessionPhase.STOPPING
        self._write_status()
        if self._is_guard_prompt_shown:
            notifier.close(GUARD_NOTIFICATION_KEY)
        if self._is_discarding:
            self._finish_the_discard(self._status.started_at)
            return
        self._carry_active_warnings_into_the_end_state()
        self._show_the_stopping_state()
        self._run_stop_step("the video", self._stop_video)
        self._run_stop_step("the audio recorder", self._stop_audio)
        audio_file = self._run_stop_step("the audio file", self._check_audio_file)
        self._run_stop_step("the files' permissions", self._make_files_private)
        transcript_source = audio_file or self._video_file
        should_transcribe, transcript_note = self._decide_transcription(transcript_source)
        saved_notice = self._announce_end_state(audio_file, transcript_note)
        listening_copy_job: ListeningCopyJob | None = None
        # A notice means something was saved, which only happens in a meeting folder (the audio and video steps need
        # one), so the folder is always set when there is a notice.
        if saved_notice is not None and self._folder is not None:
            recording = audio_file if self._has_both_audio_tracks else None
            listening_copy_job = ListeningCopyJob(recording, self._folder, saved_notice)
        recording_to_transcribe = transcript_source if should_transcribe else None
        self._mark_the_jobs_work_due(listening_copy_job, recording_to_transcribe)
        is_shutting_down = self._is_shutting_down()
        self._launch_the_jobs(listening_copy_job, recording_to_transcribe, is_shutting_down=is_shutting_down)
        self._hide_tray()
        self._stop_serving_the_session_control()
        self._start_the_catch_up(is_shutting_down=is_shutting_down)

    def _finish_the_discard(self, started_at: str) -> None:
        """Stop the recorders like any stop, delete the recording's files by their known names, and say how it ended.

        No step moves or copies the video, makes a listening copy or starts a transcription. The health warnings close
        without being reported: they describe a recording that no longer exists. A meeting folder or audio file that
        was moved or renamed while the recorder wrote it is named as left, never called discarded.

        Parameters
        ----------
        started_at
            The recording's start, as its status gives it: OBS's report names this recording's video only if it was
            written since.
        """
        self._close_health_warnings()
        self._show_the_stopping_state()
        stop_the_video = partial(self._stop_the_discards_video, started_at)
        video_to_discard = self._run_stop_step("the video", stop_the_video) or VideoToDiscard()
        moved_items: list[str] = []
        if self._recorder is not None:
            self._run_stop_step("the audio recorder", self._end_the_recorder)
            if self._folder is not None:
                # Looked for before the deletion, which leaves nothing at the old paths either; and only once the
                # recorder ran, since a start that ends before it removes its empty folder itself.
                moved_items = items_moved_during_the_recording(self._folder)
        outcome = self._delete_the_recordings_files(video_to_discard)
        consume_stop_request(self._paths)
        # Most urgent first: that OBS may still be recording is in the video's problems, or first in the outcome.
        items_left = [*video_to_discard.problems, *outcome.left_behind, *moved_items, *self._stop_problems]
        self._announce_the_discard_end(items_left)
        self._hide_tray()
        self._stop_serving_the_session_control()

    def _stop_the_discards_video(self, started_at: str) -> VideoToDiscard:
        """Stop and close OBS for a discard, and find its video, which stays where OBS wrote it.

        Parameters
        ----------
        started_at
            The recording's start, as its status gives it.

        Returns
        -------
        VideoToDiscard
            For the session's OBS, what ``obs_stop.stop_obs_for_a_discard`` decides. For an OBS the start asked to
            record and then gave up on, what ``obs_stop.find_the_video_of_a_given_up_obs`` decides. Nothing when OBS
            was never asked to record.
        """
        if self._obs is not None and not self._is_video_active:
            # A start that failed during the discard while it started OBS (``_end_a_failed_start``): that OBS is
            # closed as the start closes one it gives up, and a video it may have begun is found as a given-up OBS's.
            self._close_unused_obs()
        recordings_dir = self._settings.recordings_dir
        if self._obs is not None:
            return stop_obs_for_a_discard(
                self._obs, started_at=started_at, recordings_dir=recordings_dir, now=self._dependencies.now
            )
        if self._given_up_obs is not None:
            return find_the_video_of_a_given_up_obs(self._given_up_obs, recordings_dir=recordings_dir)
        return VideoToDiscard()

    def _delete_the_recordings_files(self, video_to_discard: VideoToDiscard) -> DiscardOutcome:
        """Delete this recording's files by their known names (see ``discard.delete_recording_files``).

        Parameters
        ----------
        video_to_discard
            Where the video is: deleted there when OBS confirmed its stop, only named when it did not.

        Returns
        -------
        DiscardOutcome
            What was left behind.
        """
        level_files: list[Path] = []
        if self._recorder is not None:
            # This recording's level files, once its recorder has started: the start deleted the earlier ones.
            level_files = [self._paths.levels_file(THEM_TRACK), self._paths.levels_file(ME_TRACK)]
        return delete_recording_files(
            self._folder,
            video_to_discard.file_to_delete,
            video_left_unconfirmed=video_to_discard.file_left_unconfirmed,
            level_files=level_files,
        )

    def _announce_the_discard_end(self, items_left: list[str]) -> None:
        """Write the discard's end to the status as a cancel, and say how it ended.

        Parameters
        ----------
        items_left
            One sentence per item left behind, most urgent first; empty when everything was deleted.
        """
        if self._status is None:
            return
        self._status.phase = SessionPhase.CANCELLED
        if self._folder is not None and not self._folder.exists():
            self._status.folder = ""  # `duotape status` must not point at a folder that is gone
        self._status.warnings = list(items_left)
        self._write_status()
        end_notice = discard_end_notice(items_left)
        self._dependencies.notifier.show(
            RECORDING_NOTIFICATION_KEY,
            end_notice.summary,
            end_notice.body,
            urgency=end_notice.urgency,
            icon=end_notice.icon,
        )

    def _close_health_warnings(self) -> None:
        """Close the health warnings on screen; their stop buttons would act on a recording that is ending."""
        for warning in sorted(self._warning_latch.active):
            self._dependencies.notifier.close(f"warning:{warning}")

    def _note_the_stop_time(self) -> None:
        """Keep the clock at the first stop request, by any route, as the end of the recorded time.

        Under systemd the stop reaches the audio recorder at once, while saving can go on for seconds after it
        (closing OBS after a stop during its start took 11 s live), so "Saved" measures up to here.
        """
        if self._stop_requested_at_s is None:
            self._stop_requested_at_s = self._dependencies.monotonic()

    def _show_the_stopping_state(self) -> None:
        """Show once that the stop is under way: the tray's stopping state, when it is shown, and its notice.

        Both say "Saving…", or "Discarding…" for a confirmed discard. Every stop shows it, so the discard question,
        which any stop makes moot, closes here. A stop during the start can ask for it up to three times (the click,
        the start seeing the stop, and the stop sequence), and a second notification would add nothing.
        """
        self._close_discard_question()
        if self._is_stopping_state_shown:
            return
        self._is_stopping_state_shown = True
        if self._is_tray_shown:
            self._draw_the_stopping_state()
        self._show_the_stopping_notice()

    def _draw_the_stopping_state(self) -> None:
        """Draw the working icon and the stopping menu, which has no stop items: "Saving…", or "Discarding…"."""
        if self._is_discarding:
            self._tray.set_state(ICON_WORKING, DISCARDING_TOOLTIP, stopping_menu(DISCARDING_STATUS))
        else:
            self._tray.set_state(ICON_WORKING, SAVING_TOOLTIP, stopping_menu(SAVING_STATUS))

    def _show_the_stopping_notice(self) -> None:
        """Say that the recording's files are being finished, or deleted, under the key of the notice it replaces.

        Without a tray icon the notice is the visible sign, so it stays on screen until the end state replaces it.
        It has no stop button: the stop is already under way.
        """
        urgency, _stop_button = self._visible_sign_urgency_and_actions()
        summary, body = (DISCARDING_STATUS, DISCARDING_BODY) if self._is_discarding else (SAVING_STATUS, SAVING_BODY)
        self._dependencies.notifier.show(RECORDING_NOTIFICATION_KEY, summary, body, urgency=urgency, icon=ICON_WORKING)

    def _carry_active_warnings_into_the_end_state(self) -> None:
        """Close the health warnings, keeping for the last notification those that mean material is missing.

        A recorder or a track that had stopped, and was still stopped when the recording ended, is a fault in the
        saved files, so its warning must not simply disappear with the session. The other warnings can describe
        something the user chose, and would turn a complete recording into one "with problems".
        """
        device_descriptions = self._device_descriptions()
        for warning in sorted(self._warning_latch.active):
            if warning in WARNINGS_OF_LOST_MATERIAL:
                warning_summary, _warning_body = describe_warning(warning, device_descriptions)
                self._stop_problems.append(f"Not resolved when the recording ended: {warning_summary}.")
            self._dependencies.notifier.close(f"warning:{warning}")

    def _decide_transcription(self, transcript_source: Path | None) -> tuple[bool, str]:
        """Consume the stop request and decide whether the transcription unit starts.

        Parameters
        ----------
        transcript_source
            The recording to transcribe, or None when nothing was saved.

        Returns
        -------
        tuple[bool, str]
            Whether to start the unit, and the note for the "Saved" notification: empty when no transcript is wanted,
            ``TRANSCRIPT_FOLLOWS_NOTE`` when one will be made, or ``TRANSCRIBER_NOT_SET_UP_NOTE`` when one was wanted
            but whisper.cpp is not set up.
        """
        wants_transcript = consume_stop_request(self._paths)
        if not (wants_transcript and self._request.transcribe and transcript_source is not None):
            return False, ""
        if not self._dependencies.is_transcriber_ready(self._request.language):
            return False, TRANSCRIBER_NOT_SET_UP_NOTE
        return True, TRANSCRIPT_FOLLOWS_NOTE

    def _announce_end_state(self, audio_file: Path | None, transcript_note: str = "") -> ButtonNotice | None:
        """Write the final status and show the last notification: saved, saved with problems, or failed.

        The transcript note, when there is one (a transcript follows, or why none will), is a body line after the
        problems and before the folder. It is not a problem, so it changes neither the summary nor the urgency.

        Parameters
        ----------
        audio_file
            The saved audio file, or None when none was saved.
        transcript_note
            That a transcript follows, or why none will, or an empty string.

        Returns
        -------
        ButtonNotice | None
            The "Saved" notification as shown, to be shown again with buttons; None when nothing was saved.
        """
        if self._status is None:
            return None
        has_recording = audio_file is not None or self._video_file is not None
        if audio_file is None and self._video_file is not None:
            self._stop_problems.append("The separate-track audio was not saved; the video has its own audio tracks.")
        recording_ended_at_s = self._stop_requested_at_s
        if recording_ended_at_s is None:
            recording_ended_at_s = self._dependencies.monotonic()
        # Defensive: a stop before the start set its clock ends as a cancel, never here.
        duration = format_timestamp(max(0.0, recording_ended_at_s - self._started_at_s))
        if not has_recording:
            summary = "Recording failed: no audio was saved"
        elif self._stop_problems:
            summary = f"Saved {duration}, with problems"
        else:
            summary = f"Saved {duration}"
        is_clean_end = has_recording and not self._stop_problems
        self._status.phase = SessionPhase.SAVED if has_recording else SessionPhase.FAILED
        self._status.warnings = list(self._stop_problems)
        for problem in self._stop_problems:
            LOGGER.warning("the stop had a problem: %s", problem)
        self._write_status()
        body_lines = list(self._stop_problems)
        if transcript_note:
            body_lines.append(transcript_note)
        body_lines.append(str(self._folder))
        body = "\n".join(body_lines)
        urgency = Urgency.NORMAL if is_clean_end else Urgency.CRITICAL
        icon = ICON_APP if is_clean_end else ICON_WARNING
        notifier = self._dependencies.notifier
        notifier.show(RECORDING_NOTIFICATION_KEY, summary, body, urgency=urgency, icon=icon)
        if not has_recording:
            return None
        return ButtonNotice(
            summary, body, icon, urgency, replaces_id=notifier.notification_id(RECORDING_NOTIFICATION_KEY)
        )

    def _run_stop_step(self, step_description: str, step: Callable[[], StopStepResult]) -> StopStepResult | None:
        """Run one step of the stop sequence; if it fails, log it and let the remaining steps run.

        Parameters
        ----------
        step_description
            What the step finishes, for the log and the last notification ("the video", "the audio recorder").
        step
            The step.

        Returns
        -------
        StopStepResult | None
            What the step returned, or None when it failed.
        """
        try:
            return step()
        except Exception:  # noqa: BLE001  (fault isolation: one failed step must not cost the files the others save)
            LOGGER.exception("stopping %s failed; the rest of the stop sequence still runs", step_description)
            self._stop_problems.append(f"Stopping {step_description} failed; {SESSION_LOG_HINT}.")
            return None

    def _stop_video(self) -> None:
        """Stop OBS's recording, collect its file into the meeting folder, and close OBS.

        After a start that gave OBS up there is no OBS to stop, but OBS may have begun late: its video is collected
        instead (``_collect_the_late_video``).
        """
        if self._given_up_obs is not None:
            self._collect_the_late_video(self._given_up_obs)
            return
        if self._obs is None or self._folder is None:
            return
        obs_file = self._obs.stop_recording()
        is_stop_confirmed = obs_file is not None or self._has_obs_confirmed_the_stop()
        video_file = obs_file if obs_file is not None and obs_file.exists() else None
        # The video is collected before OBS is asked to close, because closing can fail or hang. Within one
        # filesystem the move is a rename, which is safe even while OBS still has the file open.
        if video_file is not None and are_on_one_filesystem(video_file, self._folder):
            self._video_file = self._move_into_meeting_folder(video_file)
        if video_file is None:
            self._stop_problems.append(no_video_file_problem(self._settings.recordings_dir))
        has_exited = self._obs.shutdown()
        if not has_exited and is_stop_confirmed:
            self._stop_problems.append(OBS_STILL_OPEN_PROBLEM)
        elif not has_exited:
            self._stop_problems.insert(0, OBS_MAY_BE_RECORDING_PROBLEM)
        if video_file is not None and self._video_file is None:
            # Across filesystems a move is a copy, which has to wait until OBS has let go of the file.
            self._video_file = self._move_into_meeting_folder(video_file)
        if video_file is not None and self._video_file is None:
            self._stop_problems.append(video_not_moved_problem(video_file))

    def _collect_the_late_video(self, given_up_obs: GivenUpObs) -> None:
        """Collect the video an OBS began after the start gave it up, and say what is left of that OBS.

        The video is a short clip: once the start gave up no heartbeat came, so the control script stopped the
        recording within 15 s, unless OBS's exit ended it sooner. Only the video OBS's report named just after the
        start closed it is collected (``obs_stop.close_a_given_up_obs``): a later report may name a recording the user
        made by hand. An OBS that exited then writes nothing more, so its video is moved like any video. An OBS that
        did not exit may still hold its file, so its video is only renamed into the meeting folder (safe while OBS has
        it open), never copied, and the end names that OBS unless someone records in it by hand
        (``_name_the_given_up_obs_left_open``). A video that cannot be moved is named where it is. Nothing of OBS's is
        collected when it named nothing of this recording's.

        The video collected holds only the seconds OBS recorded late, so it is never taken for the recording (it is not
        ``_video_file``): it is never transcribed, and never makes an end without audio a save.

        Parameters
        ----------
        given_up_obs
            The OBS the start asked to record, then gave up on and closed.
        """
        if self._folder is None:
            return
        video_at_close = given_up_obs.video_at_close
        # Gone since the start closed OBS (the user deleted it, say): there is nothing left to collect or to name.
        late_video = video_at_close if video_at_close is not None and video_at_close.exists() else None
        collected_video: Path | None = None
        if late_video is not None and given_up_obs.has_exited:
            collected_video = self._move_into_meeting_folder(late_video)
        elif late_video is not None:
            collected_video = rename_video_into_meeting_folder(late_video, self._folder)
        if not given_up_obs.has_exited:
            self._name_the_given_up_obs_left_open(given_up_obs)
        if late_video is not None and collected_video is None:
            self._stop_problems.append(video_not_moved_problem(late_video))

    def _name_the_given_up_obs_left_open(self, given_up_obs: GivenUpObs) -> None:
        """Say that the given-up OBS, which did not exit, could not be closed, or first that it may still be recording.

        Its report is read now only to choose between the two: it may still be recording unless a fresh report
        confirms the stop. Neither is said while a fresh report says someone records by hand: the OBS that refreshes
        it may be the user's own.

        Parameters
        ----------
        given_up_obs
            The OBS the start asked to record, then gave up on and closed, and that did not exit.
        """
        state = given_up_obs.report.read_state()
        now = self._dependencies.now()
        if is_a_recording_started_by_hand(state, now):
            return
        if has_obs_confirmed_the_stop(state, now):
            self._stop_problems.append(OBS_STILL_OPEN_PROBLEM)
        else:
            self._stop_problems.insert(0, OBS_MAY_BE_RECORDING_PROBLEM)

    def _has_obs_confirmed_the_stop(self) -> bool:
        """Return whether OBS itself reports, in a fresh report, that it is no longer recording."""
        state = self._obs.read_state() if self._obs is not None else None
        return has_obs_confirmed_the_stop(state, self._dependencies.now())

    def _move_into_meeting_folder(self, video_file: Path) -> Path | None:
        """Move OBS's video into the meeting folder under the meeting's name; return its new path, or None."""
        if self._folder is None:
            return None
        return move_video_into_meeting_folder(video_file, self._folder)

    def _stop_audio(self) -> None:
        if self._recorder is None:
            return
        exit_code = self._end_the_recorder()
        if exit_code is None:
            self._stop_problems.append("The audio recorder had to be killed; the end of the audio may be missing.")
        elif exit_code not in CLEAN_EXIT_CODES:
            LOGGER.warning("the audio recorder exited with %s", exit_code)
            self._stop_problems.append(
                f"The audio recorder exited with an error (code {exit_code}); the audio may have stopped early."
            )

    def _end_the_recorder(self) -> int | None:
        """Stop the audio recorder: signal it unless systemd already has, wait for it, and kill it if it hangs.

        Returns
        -------
        int | None
            Its exit code, or None when it had to be killed.
        """
        if not self._dependencies.recorder_gets_stop_signal:
            self._recorder.interrupt()
        exit_code = self._wait_for_recorder_exit(RECORDER_EXIT_TIMEOUT_S)
        if exit_code is None and self._dependencies.recorder_gets_stop_signal:
            # The stop came as a signal to this process alone (e.g. `kill`), or before ffmpeg existed, so ffmpeg never
            # got one.
            self._recorder.interrupt()
            exit_code = self._wait_for_recorder_exit(RECORDER_EXIT_TIMEOUT_S)
        if exit_code is None:
            LOGGER.warning("the audio recorder did not exit in %s s; killing it", RECORDER_EXIT_TIMEOUT_S)
            self._recorder.kill()
        return exit_code

    def _wait_for_recorder_exit(self, timeout_s: float) -> int | None:
        """Poll until the recorder exits, sleeping through the dependency sleep (which keeps the tray answering)."""
        deadline_s = self._dependencies.monotonic() + timeout_s
        while self._recorder.is_alive():
            if self._dependencies.monotonic() >= deadline_s:
                return None
            self._dependencies.sleep(RECORDER_POLL_INTERVAL_S)
        return self._recorder.returncode

    def _check_audio_file(self) -> Path | None:
        """Return the audio file if it exists and can be read, noting a wrong number of tracks as a problem."""
        if self._folder is None:
            return None
        audio_file = recording_file(self._folder, AUDIO_SUFFIX)
        if not audio_file.exists():
            return None
        stream_count = self._dependencies.probe_audio_stream_count(audio_file)
        if stream_count == 0:
            self._stop_problems.append(f"The audio file cannot be read: {audio_file.name}.")
            return None
        if stream_count != EXPECTED_AUDIO_STREAMS:
            self._stop_problems.append(f"The audio file has {stream_count} of {EXPECTED_AUDIO_STREAMS} tracks.")
        self._has_both_audio_tracks = stream_count == EXPECTED_AUDIO_STREAMS
        return audio_file

    def _make_files_private(self) -> None:
        """Make the meeting folder and every file in it accessible to their owner only."""
        if self._folder is None:
            return
        try:
            self._folder.chmod(PRIVATE_DIR_MODE)
            for saved_file in self._folder.iterdir():
                if saved_file.is_file():
                    saved_file.chmod(PRIVATE_FILE_MODE)
        except OSError as err:
            LOGGER.warning("could not tighten permissions in %s: %s", self._folder, err)

    def _mark_the_jobs_work_due(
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
            self._mark_work_due(DueKind.TRANSCRIPT, recording_to_transcribe, self._request.language)

    def _mark_work_due(self, kind: DueKind, recording: Path, language: str | None = None) -> None:
        """Mark a job's work due in the recording's folder, where it stays until the job has made it or said it failed.

        Every mark goes through here. A mark that cannot be written is logged, never shown: it must not cost the job.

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
        try:
            self._dependencies.mark_work_due(recording.parent, kind, mark)
        except OSError as err:
            # The reason only: the error's own text names the meeting folder.
            LOGGER.warning("the %s mark could not be written; the job starts all the same: %s", kind, err.strerror)
        except Exception:  # noqa: BLE001  (fault isolation: a mark must never cost the job it marks)
            LOGGER.exception("the %s mark could not be written; the job starts all the same", kind)

    def _launch_the_jobs(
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

    def _is_shutting_down(self) -> bool:
        """Return whether the system or the user manager stops; a check that fails says no, so the jobs start.

        It is asked once per stop, after the marks are written: the jobs and the catch-up go by the same answer.
        """
        try:
            return self._dependencies.is_shutting_down()
        except Exception:  # noqa: BLE001  (fault isolation: the check must never cost the jobs it guards)
            LOGGER.exception("cannot tell whether the system is shutting down; the jobs start")
            return False

    def _start_the_catch_up(self, *, is_shutting_down: bool) -> None:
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
            self._dependencies.launch_transcription(recording, self._request.language)
        except (UnitError, OSError) as err:  # the unit refused to start, or its job file could not be written
            LOGGER.warning("the transcription did not start: %s", err)  # kept even when the notice cannot show
            self._dependencies.notifier.show(
                "transcript", "Transcription did not start", str(err), urgency=Urgency.CRITICAL, icon=ICON_WARNING
            )

    # --- helpers and the main loop ----------------------------------------------------------------------------

    def _write_status(self) -> None:
        if self._status is not None:
            write_status(self._paths.status_file, self._status)

    def _remove_folder_if_empty(self) -> None:
        if self._folder is not None and self._folder.exists() and not any(self._folder.iterdir()):
            self._folder.rmdir()

    def _fail_start(self, reason: str) -> None:
        """Mark and announce a start that failed, then remove what it had started: the tray, the recorder and OBS.

        Parameters
        ----------
        reason
            Why the recording did not start, shown to the user.
        """
        LOGGER.error("recording did not start: %s", reason)
        if self._status is None:
            # The start failed before this supervisor had a status. The command line left a "starting" mark, which
            # must be replaced: the after-session step would otherwise report this failure a second time.
            started_at = self._dependencies.now().isoformat(timespec="seconds")
            self._status = SessionStatus(SessionPhase.FAILED, AUDIO_MODE, started_at, folder="")
        self._status.phase = SessionPhase.FAILED
        self._write_status()
        self._dependencies.notifier.show(
            RECORDING_NOTIFICATION_KEY, START_FAILED_SUMMARY, reason, urgency=Urgency.CRITICAL, icon=ICON_WARNING
        )
        # The tray goes before the recorder and OBS are closed. That is safe, because the critical notice above stays on
        # screen in its place. Hiding it first also means its "Stop and save" cannot be clicked during the waits below,
        # which serve events: that would stop the unit and send ffmpeg a second SIGINT on top of the interrupt below.
        self._hide_tray()
        # Likewise the discard's question and `duotape discard`: a recording that did not start has nothing to discard.
        self._close_discard_question()
        self._stop_serving_the_session_control()
        if self._recorder is not None:
            self._recorder.interrupt()
            self._wait_for_recorder_exit(RECORDER_EXIT_TIMEOUT_S)
        self._close_unused_obs()

    def _cancel_start(self) -> None:
        """Mark and announce a session that was stopped before its recording began, and so saved nothing.

        A discard asked for in that time ends the same way, as "Recording discarded", or with what it left.
        """
        LOGGER.info("the recording was stopped before it began")
        self._stop_serving_the_session_control()
        if self._is_discarding:
            # The cancel deleted the audio and its log when it could; the discard deletes by the same names, with the
            # level files, and names whatever is left.
            outcome = self._delete_the_recordings_files(VideoToDiscard())
            self._announce_the_discard_end(list(outcome.left_behind))
            return
        if self._status is None:
            # Replace the command line's "starting" mark, which the after-session step would report as a crash.
            started_at = self._dependencies.now().isoformat(timespec="seconds")
            self._status = SessionStatus(SessionPhase.CANCELLED, AUDIO_MODE, started_at, folder="")
        self._status.phase = SessionPhase.CANCELLED
        if self._folder is not None and not self._folder.exists():
            # The cancel removed it; `duotape status` must not point at a folder that is gone.
            self._status.folder = ""
        self._write_status()
        self._dependencies.notifier.show(RECORDING_NOTIFICATION_KEY, CANCELLED_SUMMARY, CANCELLED_BODY, icon=ICON_IDLE)

    def _remember_stop_signal(self, _signal_number: int, _frame: object) -> None:
        self._is_stop_requested = True
        self._note_the_stop_time()

    def run(self) -> int:
        """Record until a stop signal arrives, then save; return the process exit code."""
        os.umask(PRIVATE_UMASK)
        # Until the main loop runs, a stop signal only sets a flag, so it never interrupts the start halfway.
        for stop_signal in (signal.SIGINT, signal.SIGTERM):
            signal.signal(stop_signal, self._remember_stop_signal)
        if not self.start_or_fail():
            return 1
        self._run_main_loop()
        self.stop()
        return 0

    def start_or_fail(self) -> bool:
        """Run the start sequence; if it fails, report why and clean up, or, after a confirmed discard, finish it.

        Returns
        -------
        bool
            Whether the recording started.
        """
        try:
            self.start()
        except SessionCancelledError:
            self._cancel_start()
            return False
        except SessionStartError as err:
            self._end_a_failed_start(str(err))
            return False
        except Exception as err:  # noqa: BLE001  (process boundary: whatever went wrong must be said and cleaned up)
            # Without this the supervisor would end with a traceback only the journal sees, and leave behind an
            # OBS it had launched in another unit.
            LOGGER.exception("the start sequence failed unexpectedly")
            self._end_a_failed_start(f"unexpected error: {type(err).__name__}: {err}")
            return False
        return True

    def _end_a_failed_start(self, reason: str) -> None:
        """End a start that failed: as a failed start, or, once a discard was confirmed, as that discard.

        The user was promised the discard, so it goes on through the stop (``stop``): it stops OBS and the recorder,
        deletes the recording's files, says how it ended, hides the tray and stops answering ``duotape discard``.
        "Recording did not start" would leave the audio on disk, unnamed: the after-session step finishes no failed
        session.

        Parameters
        ----------
        reason
            Why the start failed: shown to the user when no discard was confirmed, logged when one was.
        """
        if not self._is_discarding:
            self._fail_start(reason)
            return
        LOGGER.error("the start failed during a confirmed discard, which goes on: %s", reason)
        self.stop()

    def _run_main_loop(self) -> None:
        """Serve timers, the tray and notification buttons until a stop signal arrives."""
        from gi.repository import GLib

        main_loop = GLib.MainLoop()

        def quit_main_loop() -> bool:
            self._is_stop_requested = True
            self._note_the_stop_time()
            main_loop.quit()
            # The source stays installed. Once GLib removes its last source for a signal it restores the signal's
            # default action, and a second stop signal during the save would then kill the supervisor.
            return GLib.SOURCE_CONTINUE

        def on_heartbeat_timer() -> bool:
            return self.run_timer_tick(self.heartbeat)

        def on_watchdog_timer() -> bool:
            return self.run_timer_tick(self.check_health)

        for stop_signal in (signal.SIGINT, signal.SIGTERM):
            add_unix_signal_source(GLib, stop_signal, quit_main_loop)
        # A stop signal that arrived before the sources above were installed (during the start, or just after it)
        # only set the flag. Without this check the loop would run until systemd gave up on the unit.
        if self._is_stop_requested:
            return
        GLib.timeout_add_seconds(HEARTBEAT_INTERVAL_S, on_heartbeat_timer)
        GLib.timeout_add_seconds(WATCHDOG_INTERVAL_S, on_watchdog_timer)
        main_loop.run()


def sleep_serving_events(seconds: float) -> None:
    """Sleep while still dispatching GLib events, so the tray and notification buttons answer during long waits."""
    from gi.repository import GLib

    main_context = GLib.MainContext.default()
    deadline_s = time.monotonic() + seconds
    while time.monotonic() < deadline_s:
        while main_context.pending():
            main_context.iteration(False)
        time.sleep(min(EVENT_PUMP_INTERVAL_S, max(0.0, deadline_s - time.monotonic())))


def _request_unit_stop() -> None:
    """Stop the session unit; when running outside systemd (development), signal this process instead."""
    try:
        stop_unit(SESSION_UNIT, wait=False)
    except UnitError:
        os.kill(os.getpid(), signal.SIGINT)


def production_dependencies(settings: Settings, paths: RuntimePaths, launcher: Path) -> SessionDependencies:
    """Build the real dependencies: PipeWire, ffmpeg, OBS, libnotify, the tray and systemd."""
    from duotape.notifications import Notifier
    from duotape.tray import TrayIcon

    environment = dict(os.environ)

    def launch_transcription(recording: Path, language: str) -> None:
        launch_transcription_unit(recording, language, paths=paths, launcher=launcher, environment=environment)

    def launch_listening_copy(job: ListeningCopyJob) -> None:
        launch_listening_copy_unit(job, paths=paths, launcher=launcher, environment=environment)

    def start_catch_up() -> None:
        start_catch_up_unit(launcher, environment)

    return SessionDependencies(
        read_graph=read_graph,
        make_recorder=AudioRecorder,
        make_obs_backend=lambda sleep: ObsBackend(paths, settings, environment=environment, sleep=sleep),
        notifier=Notifier(),
        make_tray=lambda on_menu_item, on_host_lost, on_host_returned: TrayIcon(
            ICONS_DIR,
            item_id=SESSION_ITEM_ID,
            on_menu_item=on_menu_item,
            on_host_lost=on_host_lost,
            on_host_returned=on_host_returned,
        ),
        launch_transcription=launch_transcription,
        launch_listening_copy=launch_listening_copy,
        mark_work_due=write_due_mark,
        is_shutting_down=is_shutting_down,
        start_catch_up=start_catch_up,
        request_stop=_request_unit_stop,
        open_folder=open_folder,
        probe_audio_stream_count=count_audio_streams,
        check_missing_tools=missing_tools,
        free_space_gb=free_space_gb,
        now=datetime.now,
        monotonic=time.monotonic,
        sleep=sleep_serving_events,
        read_wireplumber_version=read_wireplumber_version,
        is_transcriber_ready=lambda language: not missing_transcriber_files(settings.transcriber, language),
        serve_control=serve_session_control,
        recorder_gets_stop_signal=SYSTEMD_INVOCATION_VARIABLE in os.environ,
        invocation_id=os.environ.get(SYSTEMD_INVOCATION_VARIABLE, ""),
    )
