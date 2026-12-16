"""The supervisor's request, its start errors and ``SessionDependencies``, the side effects it performs.

The Protocols here name what the supervisor needs of each object those dependencies build or hand over.

Kept apart from ``session.py`` so the command line, the tests and their fakes can name them apart from the supervisor.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Protocol

from duotape.audio_recorder import AudioRecordingPlan
from duotape.due_work import DueKind, DueMark
from duotape.listening_copy_job import ListeningCopyJob
from duotape.notifications import Urgency
from duotape.obs_stop import ObsToStop
from duotape.pipewire_graph import PipeWireGraph
from duotape.tray_menu import MenuItem
from duotape.wireplumber import WirePlumberVersion


class SessionStartError(RuntimeError):
    """Raised when a recording cannot start; the message is shown to the user."""


class SessionCancelledError(SessionStartError):
    """Raised when a stop request arrives before the recording has begun (by ffmpeg's first second): nothing is kept."""


class SessionRecorder(Protocol):
    """What the supervisor needs of its audio recorder (``audio_recorder.AudioRecorder``)."""

    @property
    def pid(self) -> int | None:
        """The recorder's process id, once started."""
        ...

    @property
    def returncode(self) -> int | None:
        """The recorder's exit status, once it has exited."""
        ...

    def start(self) -> None:
        """Start recording; raise ``AudioRecorderError`` when it cannot start."""

    def is_alive(self) -> bool:
        """Return whether the recorder is still running."""
        ...

    def log_tail(self) -> str:
        """Return the last lines the recorder logged."""
        ...

    def interrupt(self) -> None:
        """Ask the recorder to finish its file and exit."""

    def kill(self) -> None:
        """Stop the recorder at once."""


class SessionObsBackend(ObsToStop, Protocol):
    """What the supervisor needs of its OBS backend (``obs_backend.ObsBackend``), beyond what a discard needs."""

    def close_leftover(self) -> bool:
        """Close the OBS an earlier recording left open; return whether none is left."""
        ...

    def launch(self) -> None:
        """Start OBS; raise ``ObsUnavailableError`` when it cannot."""

    def wait_until_ready(self) -> None:
        """Wait for OBS's control script to report in; raise ``ObsUnavailableError`` when it does not."""

    def start_recording(self, desktop_device: str, mic_device: str) -> None:
        """Point OBS's audio sources at the session's devices and start recording."""

    def write_heartbeat(self) -> None:
        """Tell OBS's control script that the session is still alive."""


class SessionNotifier(Protocol):
    """What the supervisor needs of the notifier (``notifications.Notifier``)."""

    def show(
        self,
        key: str,
        summary: str,
        body: str,
        *,
        urgency: Urgency = ...,
        icon: str = ...,
        actions: Sequence[tuple[str, str]] = ...,
        on_action: Callable[[str], None] | None = ...,
    ) -> None:
        """Show a notification under ``key``, replacing the one shown under it before."""

    def can_show_buttons(self) -> bool:
        """Return whether the notification server shows buttons."""
        ...

    def notification_id(self, key: str) -> int:
        """Return the server's id of the notification shown under ``key``, or 0 when there is none."""
        ...

    def close(self, key: str) -> None:
        """Close the notification under ``key``."""


class SessionTray(Protocol):
    """What the supervisor needs of its tray icon (``tray.TrayIcon``)."""

    def show(self) -> bool:
        """Show the icon; return whether a tray host shows it now."""
        ...

    def set_state(self, icon_name: str, tooltip: str, menu: Sequence[MenuItem]) -> None:
        """Draw the icon, its tooltip and its menu."""

    def hide(self) -> None:
        """Take the icon off the bus."""


class ServedSessionControl(Protocol):
    """The session's control while it is served (``session_control.SessionControl``)."""

    def close(self) -> None:
        """Stop serving the session's control."""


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
        Starts the catch-up of missed work in its own unit (``catch_up_unit.start_catch_up_unit``): it starts again the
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
    make_recorder: Callable[[AudioRecordingPlan, Path], SessionRecorder]
    make_obs_backend: Callable[[Callable[[float], None]], SessionObsBackend]
    notifier: SessionNotifier
    make_tray: Callable[[Callable[[int], None], Callable[[], None], Callable[[], None]], SessionTray]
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
    serve_control: Callable[[Callable[[str], str]], ServedSessionControl]
    recorder_gets_stop_signal: bool = False
    invocation_id: str = ""
