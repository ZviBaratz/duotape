"""What the command line touches outside itself: ``CliDependencies``, and the real ones ``main`` runs with."""

from __future__ import annotations

import contextlib
import os
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from duotape.button_notice import ButtonNotice, NoticeButton, serve_buttons
from duotape.config import Settings, load_settings
from duotape.launcher_location import launcher_path
from duotape.notifications import OneOffNotifier, notify_once, notify_replacing
from duotape.runtime_paths import RuntimePaths, runtime_paths
from duotape.session_bus_checks import read_tray_host_presence
from duotape.systemd_units import (
    ManagerStopState,
    UnitStarter,
    read_manager_stop_state,
    start_transient_unit,
    stop_unit,
    unit_active_state,
    unit_invocation_id,
)
from duotape.transcription_turn import hold_transcription_turn
from duotape.tray_command import tray_introduced_marker_file


@dataclass
class CliDependencies:
    """What the command line touches outside itself (replaced in tests)."""

    paths: RuntimePaths
    load_settings: Callable[[], Settings]
    unit_state: Callable[[str], str]
    start_unit: UnitStarter
    stop_unit: Callable[..., None]
    notify: OneOffNotifier
    wall_clock: Callable[[], float]
    # Looked up only by the commands that start a unit, so status, stop and doctor work without a launcher.
    find_launcher: Callable[[], Path]
    environment: Mapping[str, str]
    # Closes the OBS a crashed session left open; no default, so that no test can reach a real OBS.
    close_leftover_obs: Callable[[], bool]
    # Shows a notification again with buttons and serves it; no default, so that no test can reach a real one.
    serve_buttons: Callable[[ButtonNotice, Sequence[NoticeButton]], bool]
    # Whether the command can ask a question: stdin and stderr are a terminal. No defaults, so no test reads a real one.
    is_interactive: Callable[[], bool]
    # Shows the prompt on stderr and returns the line typed on stdin; end of input returns "".
    ask: Callable[[str], str]
    # The InvocationID of a unit's current run, or None; names the recording ``discard`` asks about.
    unit_invocation_id: Callable[[str], str | None]
    # Asks the running supervisor to discard its recording; raises SessionControlError when it cannot be reached.
    request_discard: Callable[[str], str]
    # Shows a launch notice in place of the last one (the id file is the first argument); no default, as notify.
    notify_replacing: Callable[[Path, str, str], None]
    # The empty file that says the first-launch notice was shown; no default, so no test touches the real one.
    tray_introduced_marker_file: Path
    # Whether a tray shows icons: True, False, or None when it cannot be told (no PyGObject, no session bus); no
    # default, so no test asks a real bus.
    read_tray_host_presence: Callable[[], bool | None]
    # Whether another app captures a microphone now, a call (it raises PipeWireError when PipeWire cannot be read); no
    # default, so no test reads the real audio graph.
    is_call_running: Callable[[Settings], bool]
    # Whether a systemd manager is stopping, asked by a job its stop signal ends (``read_manager_stop_state``): a
    # logout or a power-off keeps its mark, a stop by hand removes it. No default, so no test asks the real managers.
    read_manager_stop_state: Callable[[], ManagerStopState]
    # Waits for the transcription turn, then holds it for a ``with`` block (``transcription_turn.py``). Only the
    # transcription unit takes it, in the runtime folder it is given.
    hold_transcription_turn: Callable[[RuntimePaths], contextlib.AbstractContextManager[None]] = hold_transcription_turn
    sleep: Callable[[float], None] = time.sleep
    # Seconds that only go forward, for the transcription's wait for the call.
    monotonic_clock: Callable[[], float] = time.monotonic


def close_leftover_obs() -> bool:
    """Close the OBS a crashed session left open; the code that does it is loaded only when this runs."""
    from duotape.crash_recovery import close_leftover_obs as close_obs_in_its_unit

    return close_obs_in_its_unit()


def is_terminal_session() -> bool:
    """Return whether both stdin and stderr are a terminal, so a question can be asked and answered."""
    return sys.stdin.isatty() and sys.stderr.isatty()


def ask_on_terminal(prompt: str) -> str:
    """Show ``prompt`` on stderr and return the line typed on stdin; end of input returns an empty string."""
    print(prompt, end="", file=sys.stderr, flush=True)
    return sys.stdin.readline()


def is_call_running(settings: Settings) -> bool:
    """Return whether another app captures a microphone now: a call, which a transcription waits out.

    The code that reads PipeWire is loaded only when this runs.

    Parameters
    ----------
    settings
        The apps whose microphone use is not a call (``[guard] ignored_capture_apps``).

    Raises
    ------
    PipeWireError
        If PipeWire cannot be read.
    """
    from duotape.audio_devices import is_call_in_progress
    from duotape.pipewire_graph import read_graph

    return is_call_in_progress(read_graph(), settings.ignored_capture_apps, ())


def request_discard(invocation_id: str) -> str:
    """Ask the supervisor to discard its recording; the code that does it is loaded only when this runs."""
    from duotape.session_control import request_discard as request_discard_over_dbus

    return request_discard_over_dbus(invocation_id)


def production_cli_dependencies() -> CliDependencies:
    """Return the real dependencies."""
    return CliDependencies(
        paths=runtime_paths(),
        load_settings=load_settings,
        unit_state=unit_active_state,
        start_unit=start_transient_unit,
        stop_unit=stop_unit,
        notify=notify_once,
        wall_clock=time.time,
        find_launcher=launcher_path,
        environment=dict(os.environ),
        close_leftover_obs=close_leftover_obs,
        serve_buttons=serve_buttons,
        is_interactive=is_terminal_session,
        ask=ask_on_terminal,
        unit_invocation_id=unit_invocation_id,
        request_discard=request_discard,
        notify_replacing=notify_replacing,
        tray_introduced_marker_file=tray_introduced_marker_file(),
        read_tray_host_presence=read_tray_host_presence,
        is_call_running=is_call_running,
        read_manager_stop_state=read_manager_stop_state,
    )
