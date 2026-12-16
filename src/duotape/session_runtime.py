"""The session supervisor's runtime: the production dependencies, the GLib main loop and the stop signals.

PyGObject is imported only inside functions (the main loop, the event pump and the tray and notifications that
``production_dependencies`` builds), so the module imports without it. The supervisor's decisions live in ``session``;
this module only wires them to the real world.
"""

from __future__ import annotations

import os
import signal
import time
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING

from duotape.audio_recorder import AudioRecorder, count_audio_streams
from duotape.catch_up_unit import start_catch_up_unit
from duotape.config import Settings
from duotape.due_work import write_due_mark
from duotape.file_manager import open_folder
from duotape.glib_signals import add_unix_signal_source
from duotape.listening_copy_job import ListeningCopyJob, launch_listening_copy_unit
from duotape.obs_backend import ObsBackend
from duotape.package_data import ICONS_DIR
from duotape.pipewire_graph import read_graph
from duotape.preflight import free_space_gb, missing_tools
from duotape.runtime_paths import RuntimePaths
from duotape.session_control import serve_session_control
from duotape.session_dependencies import SessionDependencies
from duotape.systemd_units import SESSION_UNIT, UnitError, is_shutting_down, stop_unit
from duotape.transcription import missing_transcriber_files
from duotape.transcription_job import launch_transcription_unit
from duotape.tray_protocol import SESSION_ITEM_ID
from duotape.wireplumber import read_wireplumber_version

if TYPE_CHECKING:
    # Only for the annotations: ``session`` imports this module when its supervisor runs.
    from duotape.session import SessionSupervisor

HEARTBEAT_INTERVAL_S = 2
WATCHDOG_INTERVAL_S = 5
# How often a long wait stops to answer pending events (tray and notification calls).
EVENT_PUMP_INTERVAL_S = 0.05
# systemd sets this in every unit it runs; its presence means the unit's stop signal reaches all our processes.
SYSTEMD_INVOCATION_VARIABLE = "INVOCATION_ID"


def run_main_loop(supervisor: SessionSupervisor) -> None:
    """Serve timers, the tray and notification buttons until a stop signal arrives."""
    from gi.repository import GLib

    main_loop = GLib.MainLoop()

    def quit_main_loop() -> bool:
        supervisor.note_a_stop_signal()
        main_loop.quit()
        # The source stays installed. Once GLib removes its last source for a signal it restores the signal's
        # default action, and a second stop signal during the save would then kill the supervisor.
        return GLib.SOURCE_CONTINUE

    def on_heartbeat_timer() -> bool:
        return supervisor.run_timer_tick(supervisor.heartbeat)

    def on_watchdog_timer() -> bool:
        return supervisor.run_timer_tick(supervisor.check_health)

    for stop_signal in (signal.SIGINT, signal.SIGTERM):
        add_unix_signal_source(GLib, stop_signal, quit_main_loop)
    # A stop signal that arrived before the sources above were installed (during the start, or just after it)
    # only set the flag. Without this check the loop would run until systemd gave up on the unit.
    if supervisor.is_stop_requested:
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
