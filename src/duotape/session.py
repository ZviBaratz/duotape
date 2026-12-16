"""The session supervisor: one process per recording, run as the ``duotape-session`` systemd user unit.

It starts the audio recorder (and OBS for video), shows the tray icon and notifications, watches the recording's
health and the end of the call, and on SIGINT (every stop path ends in one) finishes the files in order. Every side
effect goes through ``SessionDependencies`` so the sequences can be tested without devices, OBS or a desktop.
"""

from __future__ import annotations

import logging
import os
import signal
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TypeVar, cast

from duotape.audio_devices import DeviceResolutionError, ResolvedDevices, resolve_devices
from duotape.audio_recorder import (
    CLEAN_EXIT_CODES,
    ME_TRACK,
    THEM_TRACK,
    AudioRecorderError,
    AudioRecordingPlan,
)
from duotape.button_notice import ButtonNotice
from duotape.call_guard import GuardAction
from duotape.config import AUDIO_MODE, SECONDS_PER_MINUTE, VIDEO_MODE, Settings
from duotape.discard import (
    DISCARDING_BODY,
    DISCARDING_STATUS,
    DISCARDING_TOOLTIP,
)
from duotape.fs_utils import PRIVATE_DIR_MODE, PRIVATE_FILE_MODE, PRIVATE_UMASK, is_private
from duotape.listening_copy_job import ListeningCopyJob
from duotape.notifications import Urgency
from duotape.obs_backend import (
    LEFTOVER_OBS_STILL_OPEN,
    OBS_EXIT_TIMEOUT_S,
    OBS_READY_TIMEOUT_S,
    OBS_WINDOW_SETTLE_S,
    ObsRefusedError,
    ObsUnavailableError,
)
from duotape.obs_stop import (
    OBS_STILL_OPEN_PROBLEM,
    GivenUpObs,
    VideoSaveOutcome,
    VideoToDiscard,
    close_a_given_up_obs,
    collect_the_late_video,
    is_a_recording_started_by_hand,
    stop_obs_for_a_save,
)
from duotape.package_data import (
    ICON_APP,
    ICON_IDLE,
    ICON_RECORDING,
    ICON_RECORDING_WARNING,
    ICON_WARNING,
    ICON_WORKING,
)
from duotape.pipewire_graph import PipeWireError
from duotape.preflight import MIN_FREE_SPACE_AUDIO_GB, MIN_FREE_SPACE_VIDEO_GB
from duotape.recording_folder import (
    AUDIO_SUFFIX,
    RECORDER_LOG_NAME,
    RecordingFolderError,
    create_recording_folder,
    recording_file,
)
from duotape.runtime_paths import RuntimePaths
from duotape.session_dependencies import (
    ServedSessionControl,
    SessionCancelledError,
    SessionDependencies,
    SessionObsBackend,
    SessionRecorder,
    SessionRequest,
    SessionStartError,
    SessionTray,
)
from duotape.session_discard import (
    AUDIO_RECORDER_STOP_STEP,
    VIDEO_STOP_STEP,
    SessionDiscard,
    SessionDiscardEnd,
    SessionForTheDiscard,
)
from duotape.session_health import SessionHealth
from duotape.session_jobs import SESSION_LOG_HINT, SessionJobs
from duotape.session_notices import (
    AUTO_STOP_BODY,
    AUTO_STOP_SUMMARY,
    SEPARATE_TRACK_AUDIO_NOT_SAVED_PROBLEM,
    describe_call_ended_prompt,
    describe_end_state,
    describe_recording_notice,
    describe_soft_cap_prompt,
)
from duotape.session_state import (
    CANCELLED_BODY,
    CANCELLED_SUMMARY,
    RECORDING_NOTIFICATION_KEY,
    START_FAILED_SUMMARY,
    SessionPhase,
    SessionStatus,
    consume_stop_request,
    describe_recording,
    request_stop_without_transcription,
    write_status,
)
from duotape.transcript_text import format_timestamp
from duotape.tray_menu import (
    DISCARD_ITEM_ID,
    OPEN_FOLDER_ITEM_ID,
    STOP_AND_SAVE_ITEM_ID,
    STOP_AND_SAVE_LABEL,
    STOP_WITHOUT_TRANSCRIPT_ITEM_ID,
    recording_menu,
    stopping_menu,
)
from duotape.watchdog import (
    WARNINGS_OF_LOST_MATERIAL,
    DeviceDescriptions,
    HealthWarning,
    describe_warning,
)
from duotape.wireplumber import (
    far_side_risk_message,
    keeps_the_far_side_across_the_switch,
)

LOGGER = logging.getLogger(__name__)
StopStepResult = TypeVar("StopStepResult")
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
EXPECTED_AUDIO_STREAMS = 2
GUARD_NOTIFICATION_KEY = "guard"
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
# Why a start ended without a recording, when a stop request came first.
CANCELLED_BEFORE_RECORDING_REASON = "stopped before the recording began"
CANCELLED_IN_RECORDER_FIRST_SECOND_REASON = "stopped in the audio recorder's first second"
# Why a start failed when the audio recorder was gone at once and no stop had been requested.
RECORDER_EXITED_AT_ONCE_FAILURE = "the audio recorder exited at once"
# The stop steps only a stop that keeps the recording runs, as the log and the last notification name them.
AUDIO_FILE_STOP_STEP = "the audio file"
FILE_PERMISSIONS_STOP_STEP = "the files' permissions"
# A line of the stop's problem list, when the audio recorder did not exit in time and had to be killed.
RECORDER_KILLED_PROBLEM = "The audio recorder had to be killed; the end of the audio may be missing."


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
        # The save's jobs: their marks, their units and the catch-up after them.
        self._jobs = SessionJobs(dependencies, request.language)
        self._folder: Path | None = None
        self._devices: ResolvedDevices | None = None
        self._recorder: SessionRecorder | None = None
        self._obs: SessionObsBackend | None = None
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
        self._tray: SessionTray | None = None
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
        # The discard's question and its start: whether the question is shown, `duotape discard`'s answer, the mark.
        self._discard = SessionDiscard(
            dependencies,
            paths.status_file,
            read_session=self._read_the_session_for_the_discard,
            adopt_status=self._adopt_the_discarded_status,
            request_stop=self._request_stop,
            on_question_action=self.on_discard_question_action,
        )
        # The discard's end: it stops the recorders, deletes the recording's files and says how it ended.
        self._discard_end = SessionDiscardEnd(
            dependencies,
            paths,
            settings.recordings_dir,
            read_session=self._read_the_session_for_the_discard,
            run_stop_step=self._run_stop_step,
            close_health_warnings=self._close_health_warnings,
            show_the_stopping_state=self._show_the_stopping_state,
            close_unused_obs=self._close_unused_obs,
            end_the_recorder=self._end_the_recorder,
            write_the_status=self._write_status,
            hide_tray=self._hide_tray,
            stop_serving_the_session_control=self._stop_serving_the_session_control,
        )
        # What answers `duotape discard`: served once the status exists, until the session ends.
        self._session_control: ServedSessionControl | None = None
        self._video_note = ""
        self._far_side_warning = ""
        # False on a FAT or exFAT drive, or a share, where the meeting folder keeps the permissions it is shown with.
        self._is_folder_private = True
        self._video_file: Path | None = None
        self._stop_problems: list[str] = []
        # The health check's reading and what it remembers: the trackers, the warnings, the call-end guard.
        self._health = SessionHealth(settings, paths, dependencies)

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
        self._mark_recording(devices, video_note)
        # The audio has recorded all through OBS's start, so the clock goes on from there rather than from 00:00.
        self._update_tray(elapsed_s=dependencies.monotonic() - self._started_at_s)
        if self._is_stop_requested:
            # The stop's "Saving…" comes next; a "Recording" now would contradict the stop the user just asked for.
            return
        self._notify_recording(devices, video_note)
        if not is_video_attempted:
            self._close_leftover_obs()

    def _mark_recording(self, devices: ResolvedDevices, video_note: str) -> None:
        """Write the status of a session that now records: its phase, mode, devices and video note, in one write.

        The far side's warning is decided here, once, before the write. Nothing is written without a status, which
        the start always has by now.

        Parameters
        ----------
        devices
            The microphone and the speaker being recorded.
        video_note
            Why video is not being recorded, or an empty string.
        """
        if self._status is None:
            return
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
            raise SessionCancelledError(CANCELLED_BEFORE_RECORDING_REASON)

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
        raise SessionCancelledError(CANCELLED_IN_RECORDER_FIRST_SECOND_REASON)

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
        # Only called once the recorder has started (`_start_audio` sets it); `cast` tells the type checker so.
        recorder = cast(SessionRecorder, self._recorder)
        # Under systemd a stop signal reaches ffmpeg as well, so after a stop request its exit is the stop working.
        if recorder.is_alive() or self._is_stop_requested:
            return
        log_tail = recorder.log_tail()
        if log_tail:
            raise SessionStartError(f"{RECORDER_EXITED_AT_ONCE_FAILURE}: {log_tail}")
        raise SessionStartError(RECORDER_EXITED_AT_ONCE_FAILURE)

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
        can still find that video: a discard deletes or names it (``SessionDiscardEnd._stop_the_discards_video``), and
        a save collects it (``obs_stop.collect_the_late_video``). That video is also written to the status
        (``late_video_file``), so that after a crash the after-session step can still rename it into the meeting folder
        (``CrashedVideo.collect``).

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
            given_up_obs = close_a_given_up_obs(self._obs, started_at=status.started_at)
            self._given_up_obs = given_up_obs
            # Forgotten before the status write below, which may fail: a failed start's cleanup must not close this
            # OBS again, nor read its report again for a video.
            self._obs = None
            if given_up_obs.video_at_close is not None:
                self._note_the_late_video_in_the_status(given_up_obs.video_at_close)
            return
        if not self._obs.shutdown():
            is_recording_by_hand = is_a_recording_started_by_hand(self._obs.read_state(), self._dependencies.now())
            if not is_recording_by_hand:
                self._stop_problems.append(OBS_STILL_OPEN_PROBLEM)
        self._obs = None

    def _note_the_late_video_in_the_status(self, late_video: Path) -> None:
        """Write to the status the late video a given-up OBS's report named, so that a crash does not lose it.

        The status is the one current now, not the one before OBS was closed: a discard confirmed while the close
        waited replaced it with a copy (``SessionDiscard._begin_the_discard``). Every later write changes this status,
        and keeps the video in it.

        Parameters
        ----------
        late_video
            Where OBS wrote the video, as its report named it just after the start closed OBS.
        """
        if self._status is None:
            return
        self._status.late_video_file = str(late_video)
        self._write_status()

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
        """Show the "Recording" notification, as ``describe_recording_notice`` words it.

        Parameters
        ----------
        devices
            The microphone and the speaker being recorded.
        video_note
            Why video is unavailable, or an empty string.
        """
        notice = describe_recording_notice(
            VIDEO_MODE if self._is_video_active else AUDIO_MODE,
            devices,
            far_side_warning=self._far_side_warning,
            is_folder_private=self._is_folder_private,
            video_note=video_note,
            is_tray_shown=self._is_tray_shown,
        )
        urgency, actions = self._visible_sign_urgency_and_actions()
        self._dependencies.notifier.show(
            RECORDING_NOTIFICATION_KEY,
            notice.summary,
            notice.body,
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
        """Run the watchdog and the forgotten-recording guard once.

        ``SessionHealth`` reads the recording and keeps what the checks remember; this shows and closes the warnings,
        writes the status, stops a session that records nothing, answers the guard and redraws the tray, in that order.

        Parameters
        ----------
        elapsed_s
            The time since the recording began; None to take it from the clock.
        """
        if self._has_stopped or self._devices is None or self._status is None:
            return
        elapsed = self._dependencies.monotonic() - self._started_at_s if elapsed_s is None else elapsed_s
        health = self._health
        graph = health.read_the_audio_graph()
        # The recorder's state is read once, and only now: reading the graph is the slow part of this check, so it
        # is where a stop signal is most likely to land. Whatever is decided below is decided on this one reading.
        is_recorder_alive = self._recorder is not None and self._recorder.is_alive()
        if not is_recorder_alive and self._is_a_stop_under_way():
            return
        reading = health.read(
            elapsed,
            graph,
            devices=self._devices,
            recorder=self._recorder,
            is_recorder_alive=is_recorder_alive,
            is_video_active=self._is_video_active,
            obs=self._obs,
        )
        new_warnings, cleared_warnings = health.update_the_warnings(reading)
        self._report_warnings(new_warnings, cleared_warnings)
        if health.count_the_check_and_say_whether_to_stop(reading):
            self._stop_a_session_that_records_nothing()
            return
        self._handle_guard(health.observe_the_call(elapsed, reading))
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

    def _report_warnings(self, new_warnings: set[HealthWarning], cleared_warnings: set[HealthWarning]) -> None:
        """Show the warnings that are new, close those that cleared, and write the active ones to the status.

        The status is written only when something changed.

        Parameters
        ----------
        new_warnings
            The warnings that started at this check, shown in their sorted order.
        cleared_warnings
            The warnings that cleared at this check.
        """
        # Never true here: `check_health` has returned already on the same conditions. The guard only narrows the
        # types; were it ever to return, the latch would already hold this check's warnings.
        if self._devices is None or self._status is None:
            return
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
            self._status.warnings = sorted(str(warning) for warning in self._health.active_warnings)
            self._write_status()

    def _handle_guard(self, action: GuardAction) -> None:
        """Act on the call-end guard's verdict: show or withdraw its prompt, or stop a recording nobody kept going.

        Parameters
        ----------
        action
            What the guard decided at this check.
        """
        notifier = self._dependencies.notifier
        auto_stop_minutes = self._settings.call_end_auto_stop_s // SECONDS_PER_MINUTE
        if action is GuardAction.PROMPT_CALL_ENDED:
            prompt = describe_call_ended_prompt(auto_stop_minutes, stop_action=STOP_ACTION, keep_action=KEEP_ACTION)
        elif action is GuardAction.PROMPT_SOFT_CAP:
            soft_cap_minutes = self._settings.soft_cap_s // SECONDS_PER_MINUTE
            prompt = describe_soft_cap_prompt(
                self._settings.soft_cap_auto_stop,
                auto_stop_minutes,
                soft_cap_minutes,
                stop_action=STOP_ACTION,
                keep_action=KEEP_ACTION,
            )
        elif action is GuardAction.PROMPT_WITHDRAWN:
            notifier.close(GUARD_NOTIFICATION_KEY)
            self._is_guard_prompt_shown = False
            return
        elif action is GuardAction.AUTO_STOP:
            notifier.show(
                GUARD_NOTIFICATION_KEY, AUTO_STOP_SUMMARY, AUTO_STOP_BODY, urgency=Urgency.NORMAL, icon=ICON_WORKING
            )
            self._request_stop()
            return
        else:
            return
        self._is_guard_prompt_shown = True
        notifier.show(
            GUARD_NOTIFICATION_KEY,
            prompt.summary,
            prompt.body,
            urgency=Urgency.CRITICAL,
            icon=ICON_RECORDING_WARNING,
            actions=prompt.buttons,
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
        icon_name = ICON_RECORDING_WARNING if self._health.active_warnings else ICON_RECORDING
        status_line = describe_recording(elapsed_s, self._status.mode)
        device_descriptions = self._device_descriptions()
        warning_lines = [
            describe_warning(warning, device_descriptions)[0] for warning in sorted(self._health.active_warnings)
        ]
        menu = recording_menu(status_line, warning_lines, can_discard=self._can_discard)
        # A shown tray is a made one (`_show_tray`); `cast` tells the type checker so.
        tray = cast(SessionTray, self._tray)
        tray.set_state(icon_name, f"duotape: {status_line}", menu)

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
            self._discard.ask_whether_to_discard()

    def on_notification_action(self, action_id: str) -> None:
        """Handle a notification button."""
        if action_id == STOP_ACTION:
            self._request_stop()
        elif action_id == KEEP_ACTION:
            elapsed = self._dependencies.monotonic() - self._started_at_s
            self._health.keep_recording(elapsed)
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
        return self._discard.on_discard_request(invocation_id)

    def on_discard_question_action(self, action_id: str) -> None:
        """Handle a button of the discard question: "Discard" discards unless a stop has begun; "Keep recording" closes.

        The question has a handler of its own: its "Keep recording" has the guard prompt's action id, and must not
        answer the guard.

        Parameters
        ----------
        action_id
            ``DISCARD_ACTION`` or ``KEEP_RECORDING_ACTION``.
        """
        self._discard.answer_the_discard_question(action_id)

    @property
    def _is_discarding(self) -> bool:
        """Whether a confirmed discard is under way (it is in the status before the stop is asked for)."""
        return self._status is not None and self._status.is_discard_requested

    def _read_the_session_for_the_discard(self) -> SessionForTheDiscard:
        """Return what the discard reads of the session now."""
        has_a_stop_begun = self._is_stop_requested or self._has_stopped
        return SessionForTheDiscard(
            status=self._status,
            has_a_stop_begun=has_a_stop_begun,
            is_video_active=self._is_video_active,
            is_video_starting=self._is_video_starting,
            given_up_obs=self._given_up_obs,
            obs=self._obs,
            folder=self._folder,
            has_the_recorder_started=self._recorder is not None,
            stop_problems=tuple(self._stop_problems),
        )

    def _adopt_the_discarded_status(self, discarded_status: SessionStatus) -> None:
        """Make the status a beginning discard wrote, marked as discarded, the session's own."""
        self._status = discarded_status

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
        files instead (see ``SessionDiscardEnd.finish_the_discard``). A start that fails after a confirmed discard ends
        here too (``_end_a_failed_start``).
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
            self._discard_end.finish_the_discard(self._status.started_at)
            return
        self._carry_active_warnings_into_the_end_state()
        self._show_the_stopping_state()
        self._run_stop_step(VIDEO_STOP_STEP, self._stop_video)
        self._run_stop_step(AUDIO_RECORDER_STOP_STEP, self._stop_audio)
        audio_file = self._run_stop_step(AUDIO_FILE_STOP_STEP, self._check_audio_file)
        self._run_stop_step(FILE_PERMISSIONS_STOP_STEP, self._make_files_private)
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
        self._jobs.mark_the_jobs_work_due(listening_copy_job, recording_to_transcribe)
        is_shutting_down = self._jobs.is_shutting_down()
        self._jobs.launch_the_jobs(listening_copy_job, recording_to_transcribe, is_shutting_down=is_shutting_down)
        self._hide_tray()
        self._stop_serving_the_session_control()
        self._jobs.start_the_catch_up(is_shutting_down=is_shutting_down)

    def _close_health_warnings(self) -> None:
        """Close the health warnings on screen; their stop buttons would act on a recording that is ending."""
        for warning in sorted(self._health.active_warnings):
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
        self._discard.close_discard_question()
        if self._is_stopping_state_shown:
            return
        self._is_stopping_state_shown = True
        if self._is_tray_shown:
            self._draw_the_stopping_state()
        self._show_the_stopping_notice()

    def _draw_the_stopping_state(self) -> None:
        """Draw the working icon and the stopping menu, which has no stop items: "Saving…", or "Discarding…"."""
        # Only drawn on a shown tray, which is a made one (`_show_tray`); `cast` tells the type checker so.
        tray = cast(SessionTray, self._tray)
        if self._is_discarding:
            tray.set_state(ICON_WORKING, DISCARDING_TOOLTIP, stopping_menu(DISCARDING_STATUS))
        else:
            tray.set_state(ICON_WORKING, SAVING_TOOLTIP, stopping_menu(SAVING_STATUS))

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
        for warning in sorted(self._health.active_warnings):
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
            self._stop_problems.append(SEPARATE_TRACK_AUDIO_NOT_SAVED_PROBLEM)
        recording_ended_at_s = self._stop_requested_at_s
        if recording_ended_at_s is None:
            recording_ended_at_s = self._dependencies.monotonic()
        # Defensive: a stop before the start set its clock ends as a cancel, never here.
        duration = format_timestamp(max(0.0, recording_ended_at_s - self._started_at_s))
        notice = describe_end_state(
            has_recording=has_recording,
            duration=duration,
            problems=self._stop_problems,
            transcript_note=transcript_note,
            folder=self._folder,
        )
        is_clean_end = has_recording and not self._stop_problems
        self._status.phase = SessionPhase.SAVED if has_recording else SessionPhase.FAILED
        self._status.warnings = list(self._stop_problems)
        for problem in self._stop_problems:
            LOGGER.warning("the stop had a problem: %s", problem)
        self._write_status()
        urgency = Urgency.NORMAL if is_clean_end else Urgency.CRITICAL
        icon = ICON_APP if is_clean_end else ICON_WARNING
        notifier = self._dependencies.notifier
        notifier.show(RECORDING_NOTIFICATION_KEY, notice.summary, notice.body, urgency=urgency, icon=icon)
        if not has_recording:
            return None
        return ButtonNotice(
            notice.summary, notice.body, icon, urgency, replaces_id=notifier.notification_id(RECORDING_NOTIFICATION_KEY)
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

        That is ``obs_stop.stop_obs_for_a_save``. After a start that gave OBS up there is no OBS to stop, but OBS may
        have begun late: its video is collected instead (``obs_stop.collect_the_late_video``). What they found is taken
        in even when they raise midway: the video already collected, and the problems already found, which then come
        before the failed step's own ("Stopping the video failed").
        """
        if self._folder is None:
            return
        outcome = VideoSaveOutcome()
        try:
            if self._given_up_obs is not None:
                collect_the_late_video(
                    self._given_up_obs, folder=self._folder, now=self._dependencies.now, outcome=outcome
                )
            elif self._obs is not None:
                stop_obs_for_a_save(
                    self._obs,
                    folder=self._folder,
                    recordings_dir=self._settings.recordings_dir,
                    now=self._dependencies.now,
                    outcome=outcome,
                )
        finally:
            self._video_file = outcome.video_file
            outcome.add_problems_to(self._stop_problems)

    def _stop_audio(self) -> None:
        if self._recorder is None:
            return
        exit_code = self._end_the_recorder()
        if exit_code is None:
            self._stop_problems.append(RECORDER_KILLED_PROBLEM)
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
        # Only called once the recorder has started (`_start_audio` sets it); `cast` tells the type checker so.
        recorder = cast(SessionRecorder, self._recorder)
        if not self._dependencies.recorder_gets_stop_signal:
            recorder.interrupt()
        exit_code = self._wait_for_recorder_exit(RECORDER_EXIT_TIMEOUT_S)
        if exit_code is None and self._dependencies.recorder_gets_stop_signal:
            # The stop came as a signal to this process alone (e.g. `kill`), or before ffmpeg existed, so ffmpeg never
            # got one.
            recorder.interrupt()
            exit_code = self._wait_for_recorder_exit(RECORDER_EXIT_TIMEOUT_S)
        if exit_code is None:
            LOGGER.warning("the audio recorder did not exit in %s s; killing it", RECORDER_EXIT_TIMEOUT_S)
            recorder.kill()
        return exit_code

    def _wait_for_recorder_exit(self, timeout_s: float) -> int | None:
        """Poll until the recorder exits, sleeping through the dependency sleep (which keeps the tray answering)."""
        # Only called once the recorder has started (`_start_audio` sets it); `cast` tells the type checker so.
        recorder = cast(SessionRecorder, self._recorder)
        deadline_s = self._dependencies.monotonic() + timeout_s
        while recorder.is_alive():
            if self._dependencies.monotonic() >= deadline_s:
                return None
            self._dependencies.sleep(RECORDER_POLL_INTERVAL_S)
        return recorder.returncode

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

    # --- helpers and the run ----------------------------------------------------------------------------------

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
        self._discard.close_discard_question()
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
            outcome = self._discard_end.delete_the_recordings_files(VideoToDiscard())
            self._discard_end.announce_the_discard_end(list(outcome.left_behind))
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

    @property
    def is_stop_requested(self) -> bool:
        """Whether a stop was asked for, by a stop signal or any other route."""
        return self._is_stop_requested

    def note_a_stop_signal(self) -> None:
        """Remember that a stop signal arrived: the stop is asked for, and the recorded time ends here."""
        self._is_stop_requested = True
        self._note_the_stop_time()

    def _remember_stop_signal(self, _signal_number: int, _frame: object) -> None:
        self.note_a_stop_signal()

    def run(self) -> int:
        """Record until a stop signal arrives, then save; return the process exit code."""
        # Imported here, so importing this module does not load the production wiring.
        from duotape.session_runtime import run_main_loop

        os.umask(PRIVATE_UMASK)
        # Until the main loop runs, a stop signal only sets a flag, so it never interrupts the start halfway.
        for stop_signal in (signal.SIGINT, signal.SIGTERM):
            signal.signal(stop_signal, self._remember_stop_signal)
        if not self.start_or_fail():
            return 1
        run_main_loop(self)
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
