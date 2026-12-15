"""The session's health check: what it reads of the recording, and what the watchdog and the call-end guard make of it.

Each check reads the audio graph, the level files and OBS's report into ``HealthInputs``, and gives the supervisor
what it must act on: the warnings that are new and those that cleared, whether nothing has been recorded for long
enough to stop, and the call-end guard's action. The trackers, the warning latch, the count of checks that found
nothing recording and the guard keep their state here between checks. Nothing here shows, writes or stops: the
supervisor does, in its own order, and asks for each verdict at the step that needs it.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from duotape.audio_devices import ResolvedDevices, is_call_in_progress
from duotape.audio_recorder import ME_TRACK, THEM_TRACK
from duotape.call_guard import CallEndGuard, GuardAction
from duotape.config import Settings
from duotape.level_meter import SilenceTracker, TwoTrackStallTracker, latest_level_dbfs, levels_file_size
from duotape.obs_backend import OBS_STATE_STALE_AFTER_S
from duotape.pipewire_graph import PipeWireError, PipeWireGraph, foreign_streams
from duotape.runtime_paths import RuntimePaths
from duotape.session_dependencies import SessionDependencies, SessionObsBackend, SessionRecorder
from duotape.watchdog import HealthInputs, HealthWarning, WarningLatch, assess_health

# The `duotape.session` logger, not this module's own: these lines logged as `duotape.session` before they moved out
# of session.py.
LOGGER = logging.getLogger("duotape.session")
# How many health checks in a row must find nothing recording before the session stops itself. A dead ffmpeg is
# final, so audio-only needs one. Whether OBS records is read from its last report, and one stale report (the first
# check after a resume from suspend, say) must not end a live video.
NOTHING_RECORDED_CHECKS_AUDIO_ONLY = 1
NOTHING_RECORDED_CHECKS_WITH_VIDEO = 2
# During a video session OBS is duotape's own and captures the microphone too; it is not "a call".
OBS_APPLICATION_NAME = "OBS"


@dataclass(frozen=True)
class HealthReading:
    """What one health check read of the recording.

    Attributes
    ----------
    inputs
        The observation the watchdog assesses.
    is_call_running
        Whether another application captures a microphone, for the call-end guard; None when the audio graph could
        not be read.
    """

    inputs: HealthInputs
    is_call_running: bool | None


class SessionHealth:
    """Reads the recording's health at each check, and keeps what the checks remember between them.

    Parameters
    ----------
    settings
        duotape's settings: the applications that are not a call, and the guard's times.
    paths
        The runtime files, for the tracks' level files.
    dependencies
        The session's side effects (see ``SessionDependencies``): the audio graph and the clock are read through them.
    """

    def __init__(self, settings: Settings, paths: RuntimePaths, dependencies: SessionDependencies) -> None:
        self._settings = settings
        self._paths = paths
        self._dependencies = dependencies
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

    @property
    def active_warnings(self) -> set[HealthWarning]:
        """The warnings active since the last check (a copy)."""
        return self._warning_latch.active

    def read_the_audio_graph(self) -> PipeWireGraph | None:
        """Read the audio graph, the slow part of a check; log a graph that cannot be read.

        Returns
        -------
        PipeWireGraph | None
            The graph, or None when PipeWire could not be read.
        """
        try:
            return self._dependencies.read_graph()
        except PipeWireError as err:
            LOGGER.warning("cannot read the audio graph: %s", err)
            return None

    def read(
        self,
        elapsed_s: float,
        graph: PipeWireGraph | None,
        *,
        devices: ResolvedDevices,
        recorder: SessionRecorder | None,
        is_recorder_alive: bool,
        is_video_active: bool,
        obs: SessionObsBackend | None,
    ) -> HealthReading:
        """Read the graph's devices, call and speaker streams, the level files and OBS's report; update the trackers.

        From the graph it works out whether the recorded devices are present, whether a call is running and whether an
        application plays to the recorded speaker. The level files are read before OBS's report (read only in a video
        session), and the silence tracker is updated last.

        Parameters
        ----------
        elapsed_s
            The time since the recording began.
        graph
            The audio graph read at the start of this check, or None when it could not be read.
        devices
            The recorded devices.
        recorder
            The audio recorder, whose own process is not a call.
        is_recorder_alive
            Whether the audio recorder was running when this check read it (once).
        is_video_active
            Whether this session records video: OBS is then its own, and its report is read.
        obs
            The session's OBS backend, if any.

        Returns
        -------
        HealthReading
            The watchdog's inputs, and whether a call is running for the guard.
        """
        own_process_ids = {pid for pid in (getattr(recorder, "pid", None),) if pid}
        own_app_names = (OBS_APPLICATION_NAME,) if is_video_active else ()
        ignored_apps = (*self._settings.ignored_capture_apps, *own_app_names)
        speaker_node = graph.node_by_name(devices.speaker.name) if graph else None
        microphone_node = graph.node_by_name(devices.microphone.name) if graph else None
        call_in_progress = graph is not None and is_call_in_progress(graph, ignored_apps, own_process_ids)
        sink_streams = graph.streams_playing_to(speaker_node.id) if graph and speaker_node else []
        mic_levels_file = self._paths.levels_file(ME_TRACK)
        mic_level = latest_level_dbfs(mic_levels_file)
        far_side_levels_size = levels_file_size(self._paths.levels_file(THEM_TRACK))
        track_stalls = self._track_stall_tracker.update(
            elapsed_s, mic_size_bytes=levels_file_size(mic_levels_file), far_side_size_bytes=far_side_levels_size
        )
        video_active = self._is_video_recording(obs) if is_video_active else None
        inputs = HealthInputs(
            elapsed_s=elapsed_s,
            recorder_alive=is_recorder_alive,
            speaker_present=graph is None or speaker_node is not None,
            microphone_present=graph is None or microphone_node is not None,
            mic_silent_for_s=self._silence_tracker.update(elapsed_s, mic_level),
            call_in_progress=call_in_progress,
            sink_has_app_stream=bool(foreign_streams(sink_streams, ignored_apps, own_process_ids)),
            video_expected=is_video_active,
            video_active=video_active,
            mic_stalled_for_s=track_stalls.mic_stalled_for_s,
            far_side_stalled_for_s=track_stalls.far_side_stalled_for_s,
            far_side_growths_since_mic_grew=track_stalls.far_side_growths_since_mic_grew,
            mic_growths_since_far_side_grew=track_stalls.mic_growths_since_far_side_grew,
        )
        # Without a graph nobody knows whether the call is still running. Counting that as "the call ended" would,
        # after a few minutes of pw-dump failures, stop a live recording, so the guard is told it is unknown.
        is_call_running = call_in_progress if graph is not None else None
        return HealthReading(inputs, is_call_running)

    def _is_video_recording(self, obs: SessionObsBackend | None) -> bool:
        """Return whether OBS reports recording, in a report fresh enough to trust (a dead OBS writes nothing)."""
        state = obs.read_state() if obs is not None else None
        if state is None:
            return False
        state_age_s = self._dependencies.now().timestamp() - state.written_at
        return state.recording and state_age_s <= OBS_STATE_STALE_AFTER_S

    def update_the_warnings(self, reading: HealthReading) -> tuple[set[HealthWarning], set[HealthWarning]]:
        """Assess a reading, and latch its warnings: each is shown once when it starts and closed once when it clears.

        Parameters
        ----------
        reading
            This check's reading.

        Returns
        -------
        tuple[set[HealthWarning], set[HealthWarning]]
            The warnings that are new, and those that cleared.
        """
        return self._warning_latch.update(assess_health(reading.inputs))

    def count_the_check_and_say_whether_to_stop(self, reading: HealthReading) -> bool:
        """Count this check if it found nothing recording, or start the count again; return whether the session stops.

        Not a pure question: each call moves the count, so a check calls it once, after its warnings are shown.

        Parameters
        ----------
        reading
            This check's reading: whether the audio recorder ran, and whether OBS reported recording.

        Returns
        -------
        bool
            Whether enough checks in a row found neither the audio recorder nor the video recording.
        """
        inputs = reading.inputs
        is_recording_nothing = not inputs.recorder_alive and inputs.video_active is not True
        self._checks_that_found_nothing_recording = (
            self._checks_that_found_nothing_recording + 1 if is_recording_nothing else 0
        )
        checks_needed = (
            NOTHING_RECORDED_CHECKS_WITH_VIDEO if inputs.video_expected else NOTHING_RECORDED_CHECKS_AUDIO_ONLY
        )
        return self._checks_that_found_nothing_recording >= checks_needed

    def observe_the_call(self, elapsed_s: float, reading: HealthReading) -> GuardAction:
        """Tell the call-end guard whether the call runs, and return the action it calls for.

        Parameters
        ----------
        elapsed_s
            The time since the recording began.
        reading
            This check's reading.

        Returns
        -------
        GuardAction
            A prompt, its withdrawal, an auto-stop, or nothing.
        """
        return self._guard.observe(elapsed_s, reading.is_call_running)

    def keep_recording(self, elapsed_s: float) -> None:
        """Pass a "Keep recording" answer to the call-end guard, which then resets what raised its question.

        Parameters
        ----------
        elapsed_s
            The time since the recording began, when the answer came.
        """
        self._guard.keep_recording(elapsed_s)
