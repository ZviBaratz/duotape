"""The supervisor's request, its start errors and ``SessionDependencies``, the side effects it performs.

Kept apart from ``session.py`` so the command line, the tests and their fakes can name them apart from the supervisor.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from duotape.audio_recorder import AudioRecordingPlan
from duotape.due_work import DueKind, DueMark
from duotape.listening_copy_job import ListeningCopyJob
from duotape.pipewire_graph import PipeWireGraph
from duotape.wireplumber import WirePlumberVersion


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
