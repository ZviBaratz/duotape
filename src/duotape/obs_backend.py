"""Video through OBS: launch it in its own unit, and drive it through the control script's private files.

OBS runs in the ``duotape-obs`` unit, outside the session unit, so the session's stop signal never reaches it and it
is never killed (a killed OBS offers Safe Mode on its next launch, which disables scripts). The supervisor writes
commands and a heartbeat; the Lua control script inside OBS answers through ``state.json``.

OBS is closed the way its close button would close it, with SIGINT; SIGTERM would make OBS 32.1 segfault on its way
out. A hidden OBS 32.1 can ignore close requests while its window has never been shown (obsproject/obs-studio#13494), so
the control script, in duotape's unit only, gives that window its platform window once OBS has loaded, and says so in
``state.json``: SIGINT then closes OBS with its window still hidden. When a fresh report does not vouch for that, or
OBS is still open ``OBS_HIDDEN_EXIT_TIMEOUT_S`` after SIGINT, its window is shown from its tray menu, which it needs to
close, and it gets SIGINT (again).
"""

from __future__ import annotations

import json
import logging
import os
import signal
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from duotape.config import Settings
from duotape.fs_utils import atomic_write_text
from duotape.obs_installation import installation_problem, is_obs_running
from duotape.obs_leftover import LeftoverObs
from duotape.obs_setup import (
    default_obs_config_dir,
    install_control_script,
    is_meeting_setup_complete,
    obs_recordings_dir_problem,
)
from duotape.obs_tray_window import show_obs_unit_window
from duotape.preflight import OBS_ALREADY_OPEN_PROBLEM, OBS_NOT_SET_UP_PROBLEM
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import (
    OBS_UNIT,
    is_unit_gone,
    signal_unit,
    start_transient_unit,
    stop_unit,
    unit_active_state,
)

LOGGER = logging.getLogger(__name__)
OBS_READY_TIMEOUT_S = 20
RECORDING_START_TIMEOUT_S = 10
RECORDING_STOP_TIMEOUT_S = 15
# How long OBS may take to exit after its stop signal; the OBS unit's stop timeout too, so systemd gives up then.
OBS_EXIT_TIMEOUT_S = 20
# How long OBS whose control script prepared its hidden window is given to exit on SIGINT, before its window is shown.
# OBS 32.1 exits in 0.1-0.2 s once SIGINT reaches its close (2026-11-24).
OBS_HIDDEN_EXIT_TIMEOUT_S = 5
# Set in the OBS unit's environment only: the control script prepares OBS's hidden window for close only when it is
# set, so an OBS the user opened is left alone (duotape-control.lua reads the same name and value).
OBS_UNIT_MARKER_VARIABLE = "DUOTAPE_OBS_UNIT"
OBS_UNIT_MARKER_VALUE = "1"
# Time for a window shown from the tray to appear before OBS is asked to close.
OBS_WINDOW_SETTLE_S = 1.0
POLL_INTERVAL_S = 0.25
# The OBS control script rewrites its state every 2 s; older than this means OBS is gone.
OBS_STATE_STALE_AFTER_S = 10
STOPPED_UNIT_STATES = ("inactive", "failed")
CONTROL_FILES_ERROR = "OBS's control files cannot be written"
# OBS's log folder, in its configuration folder: it names why OBS refused to record.
OBS_LOG_DIR_NAME = "logs"
LEFTOVER_OBS_STILL_OPEN = "the OBS the last recording left open could not be closed — close it to record video"
OBS_UNIT_DESCRIPTION = "duotape OBS video recorder"
# The control script's one error that is no refusal (duotape-control.lua, ``stop_if_supervisor_lost``): it asked OBS to
# record, then stopped the recording once no heartbeat came, so a short video may exist.
HEARTBEAT_LOST_ERROR = "supervisor heartbeat lost"
# OBS is stopped with SIGINT, which runs the same code as its window's close button (save, close the window, then
# shut libobs down). OBS 32 answers SIGTERM with a bare quit() that shuts libobs down before destroying the window,
# and segfaults on the way out. It is never sent SIGKILL: a killed OBS offers Safe Mode on its next launch.
OBS_UNIT_PROPERTIES = [
    "KillSignal=SIGINT",
    f"TimeoutStopSec={OBS_EXIT_TIMEOUT_S}",
    "SendSIGKILL=no",
    f"Environment={OBS_UNIT_MARKER_VARIABLE}={OBS_UNIT_MARKER_VALUE}",
]


class ObsUnavailableError(RuntimeError):
    """Raised when video cannot be recorded; the message is the reason shown to the user."""


class ObsRefusedError(ObsUnavailableError):
    """Raised when the control script refuses a start: it never asked OBS to record, so nothing of it exists."""


@dataclass(frozen=True)
class ObsScriptState:
    """What the control script last reported.

    ``window_prepared_for_close`` says that the script gave OBS's hidden window its platform window, so SIGINT closes
    OBS without the window being shown; a script from before that never reports it.
    """

    loaded: bool
    seq_handled: int
    recording: bool
    started_by_duotape: bool
    last_recording: str
    error: str
    written_at: int
    window_prepared_for_close: bool = False


def read_script_state(path: Path) -> ObsScriptState | None:
    """Read the control script's ``state.json``; None when it is missing or unreadable."""
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        return ObsScriptState(
            loaded=bool(saved.get("loaded", False)),
            seq_handled=int(saved.get("seq_handled", 0)),
            recording=bool(saved.get("recording", False)),
            started_by_duotape=bool(saved.get("started_by_duotape", False)),
            last_recording=str(saved.get("last_recording", "")),
            error=str(saved.get("error", "")),
            written_at=int(saved.get("written_at", 0)),
            window_prepared_for_close=bool(saved.get("window_prepared_for_close", False)),
        )
    except FileNotFoundError:
        return None
    except (OSError, json.JSONDecodeError, TypeError, ValueError, AttributeError):
        return None


class ObsBackend:
    """Launches, drives and shuts down the OBS instance that records a session's video.

    Parameters
    ----------
    paths
        The runtime files shared with the control script.
    settings
        The OBS profile and collection names.
    clock, sleep, wall_clock
        Time sources (replaced in tests): a monotonic clock for timeouts, and epoch seconds for the heartbeat.
    is_obs_running, installation_problem, setup_complete, install_script
        Preflight checks and the script installer (replaced in tests).
    start_unit, stop_unit, signal_unit, unit_state, is_unit_gone
        systemd unit control (replaced in tests).
    show_window
        Shows OBS's window if it is hidden in the tray; returns whether it did (replaced in tests).
    close_leftover_obs
        Closes the OBS an earlier recording left open in duotape's unit; returns whether none is left (replaced in
        tests).
    environment
        The environment passed to the OBS unit (the desktop session variables).
    obs_config_dir
        OBS's configuration folder, where the Meeting profile and OBS's log are (replaced in tests).
    """

    def __init__(
        self,
        paths: RuntimePaths,
        settings: Settings,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
        wall_clock: Callable[[], float] = time.time,
        is_obs_running: Callable[[], bool] = is_obs_running,
        installation_problem: Callable[[], str | None] = installation_problem,
        setup_complete: Callable[[], bool] | None = None,
        install_script: Callable[[], Path] = install_control_script,
        start_unit: Callable[..., None] = start_transient_unit,
        stop_unit: Callable[..., None] = stop_unit,
        signal_unit: Callable[[str, signal.Signals], None] = signal_unit,
        unit_state: Callable[[str], str] = unit_active_state,
        is_unit_gone: Callable[[str], bool] = is_unit_gone,
        show_window: Callable[[], bool] = show_obs_unit_window,
        close_leftover_obs: Callable[[], bool] | None = None,
        environment: Mapping[str, str] | None = None,
        obs_config_dir: Path | None = None,
    ) -> None:
        self._paths = paths
        self._obs_config_dir = obs_config_dir or default_obs_config_dir()
        self._settings = settings
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._is_obs_running = is_obs_running
        self._installation_problem = installation_problem
        self._setup_complete = setup_complete or (lambda: is_meeting_setup_complete(self._obs_config_dir, settings))
        self._install_script = install_script
        self._start_unit = start_unit
        self._stop_unit = stop_unit
        self._signal_unit = signal_unit
        self._unit_state = unit_state
        self._is_unit_gone = is_unit_gone
        self._show_window = show_window
        self._close_leftover_obs = (
            close_leftover_obs
            or LeftoverObs(
                clock=clock,
                sleep=sleep,
                exit_timeout_s=OBS_EXIT_TIMEOUT_S,
                hidden_exit_timeout_s=OBS_HIDDEN_EXIT_TIMEOUT_S,
                window_settle_s=OBS_WINDOW_SETTLE_S,
                poll_interval_s=POLL_INTERVAL_S,
            ).close
        )
        self._environment: Mapping[str, str] = os.environ if environment is None else environment
        self._sequence = 0
        self._launched = False

    def close_leftover(self) -> bool:
        """Close the OBS an earlier recording left open, without launching one; return whether none is left."""
        return self._close_leftover_obs()

    def launch(self) -> None:
        """Start OBS with the Meeting profile in its own unit.

        Raises
        ------
        ObsUnavailableError
            If OBS is missing, sandboxed or too old, already open, not set up, saves to a folder that is not there,
            its control files cannot be written, or its unit cannot start. The OBS an earlier recording left open
            is closed first, and is a reason only when it cannot be.
        """
        obs_problem = self._installation_problem()
        if obs_problem is not None:
            raise ObsUnavailableError(obs_problem)
        if not self._close_leftover_obs():
            raise ObsUnavailableError(LEFTOVER_OBS_STILL_OPEN)
        if self._is_obs_running():
            raise ObsUnavailableError(OBS_ALREADY_OPEN_PROBLEM)
        if not self._setup_complete():
            raise ObsUnavailableError(OBS_NOT_SET_UP_PROBLEM)
        recordings_dir_problem = obs_recordings_dir_problem(self._obs_config_dir, self._settings)
        if recordings_dir_problem is not None:
            raise ObsUnavailableError(recordings_dir_problem)
        try:
            self._install_script()
            for stale_file in (self._paths.obs_command_file, self._paths.obs_state_file):
                stale_file.unlink(missing_ok=True)
            self.write_heartbeat()
        except OSError as err:
            raise ObsUnavailableError(f"{CONTROL_FILES_ERROR}: {err}") from err
        obs_command = [
            "obs", "--profile", self._settings.obs_profile, "--collection", self._settings.obs_collection,
            "--minimize-to-tray",
        ]  # fmt: skip
        try:
            self._start_unit(
                OBS_UNIT,
                obs_command,
                properties=OBS_UNIT_PROPERTIES,
                environment=self._environment,
                description=OBS_UNIT_DESCRIPTION,
            )
        except RuntimeError as err:
            raise ObsUnavailableError(f"OBS could not be started: {err}") from err
        self._launched = True

    def _wait_for_state(self, is_done: Callable[[ObsScriptState], bool], timeout_s: float) -> ObsScriptState | None:
        deadline_s = self._clock() + timeout_s
        while self._clock() < deadline_s:
            # The main loop's heartbeat timer is not running during these waits; a stale heartbeat would make the
            # control script stop the recording it just started (fail-closed).
            try:
                self.write_heartbeat()
            except OSError as err:
                # The wait then ends by its own timeout, and the script stops a recording nobody vouches for.
                LOGGER.debug("could not write the heartbeat while waiting for OBS: %s", err)
            state = read_script_state(self._paths.obs_state_file)
            if state is not None and is_done(state):
                return state
            self._sleep(POLL_INTERVAL_S)
        return None

    def wait_until_ready(self, timeout_s: float = OBS_READY_TIMEOUT_S) -> None:
        """Wait for the control script to report in.

        Raises
        ------
        ObsUnavailableError
            If it does not within the timeout (OBS may be showing a prompt such as Safe Mode).
        """
        if self._wait_for_state(lambda state: state.loaded, timeout_s) is None:
            raise ObsUnavailableError(
                f"OBS did not load its control script within {timeout_s:.0f} s "
                "(it may be showing a prompt, such as Safe Mode)"
            )

    def _send_command(self, action: str, **devices: str) -> int:
        self._sequence += 1
        command = {"seq": self._sequence, "action": action, **devices}
        atomic_write_text(self._paths.obs_command_file, json.dumps(command))
        return self._sequence

    def start_recording(
        self, desktop_device: str, mic_device: str, timeout_s: float = RECORDING_START_TIMEOUT_S
    ) -> None:
        """Point OBS's audio sources at the session's devices and start recording.

        Raises
        ------
        ObsRefusedError
            If the control script reports that it refused the start: it refuses before it asks OBS to record (OBS was
            already recording, or the action is unknown), so nothing of this recording exists.
        ObsUnavailableError
            If the command cannot be written, OBS does not start recording in time (it may still begin later), or the
            control script stopped the recording it began because no heartbeat came (``HEARTBEAT_LOST_ERROR``).
        """
        try:
            self.write_heartbeat()
            sequence = self._send_command("start", desktop_device=desktop_device, mic_device=mic_device)
        except OSError as err:
            raise ObsUnavailableError(f"{CONTROL_FILES_ERROR}: {err}") from err

        def has_started(state: ObsScriptState) -> bool:
            return state.seq_handled >= sequence and (state.recording or bool(state.error))

        state = self._wait_for_state(has_started, timeout_s)
        if state is None:
            obs_log_dir = self._obs_config_dir / OBS_LOG_DIR_NAME
            raise ObsUnavailableError(
                f"OBS did not start recording within {timeout_s:.0f} s; OBS's log is in {obs_log_dir}"
            )
        error_message = f"OBS refused to record: {state.error}"
        if state.error == HEARTBEAT_LOST_ERROR:
            # OBS was asked to record and began, so the start gives it up as after a timeout.
            raise ObsUnavailableError(error_message)
        if state.error:
            raise ObsRefusedError(error_message)

    def write_heartbeat(self) -> None:
        """Tell the control script the supervisor is alive (it stops a duotape recording when this goes stale)."""
        atomic_write_text(self._paths.obs_heartbeat_file, str(int(self._wall_clock())))

    def read_state(self) -> ObsScriptState | None:
        """Return the control script's latest report."""
        return read_script_state(self._paths.obs_state_file)

    def stop_recording(self, timeout_s: float = RECORDING_STOP_TIMEOUT_S) -> Path | None:
        """Stop recording and return the recorded file, or None if OBS did not confirm in time.

        It never raises: it runs inside the supervisor's stop sequence, whose other steps must still happen. A stop
        command that cannot be written also returns None; OBS then stops by itself once the heartbeat goes stale.
        """
        try:
            sequence = self._send_command("stop")
        except OSError as err:
            LOGGER.warning("could not write the stop command for OBS: %s", err)
            return None

        def has_stopped(state: ObsScriptState) -> bool:
            return state.seq_handled >= sequence and not state.recording

        state = self._wait_for_state(has_stopped, timeout_s)
        if state is None:
            LOGGER.warning("OBS did not confirm the stop within %.0f s", timeout_s)
            return None
        return Path(state.last_recording) if state.last_recording else None

    def shutdown(self, timeout_s: float = OBS_EXIT_TIMEOUT_S) -> bool:
        """Close the OBS this session launched; return whether it has exited (True when there was none).

        When a fresh report of the control script vouches for OBS's prepared window, the unit's stop sends SIGINT
        with the window hidden; should OBS still be open ``OBS_HIDDEN_EXIT_TIMEOUT_S`` later, its window is shown and
        it gets SIGINT again. Otherwise its window is shown before the stop, as a hidden OBS 32.1 needs. Either way
        the wait for its exit ends ``timeout_s`` after the stop, as systemd's does. It never raises, for the same
        reason as ``stop_recording``.
        """
        if not self._launched:
            return True
        is_window_prepared = self._is_window_prepared_for_close()
        if not is_window_prepared:
            # A hidden OBS ignores the stop signal; once its window is shown, SIGINT closes it like the close button.
            self._show_window_and_let_it_settle()
        try:
            self._stop_unit(OBS_UNIT, wait=False)
        except RuntimeError as err:
            LOGGER.warning("could not stop OBS: %s", err)
            return False
        deadline_s = self._clock() + timeout_s
        hidden_exit_deadline_s = self._clock() + OBS_HIDDEN_EXIT_TIMEOUT_S
        if is_window_prepared and not self._wait_until_obs_unit_stops(hidden_exit_deadline_s):
            LOGGER.warning(
                "OBS did not close with its window hidden within %s s; showing it", OBS_HIDDEN_EXIT_TIMEOUT_S
            )
            self._show_window_and_let_it_settle()
            self._send_sigint_again()
        if self._wait_until_obs_unit_stops(deadline_s):
            self._launched = False
            return True
        return False

    def _is_window_prepared_for_close(self) -> bool:
        """Return whether a report of the control script, fresh enough to trust, says OBS's window was prepared."""
        state = self.read_state()
        if state is None:
            return False
        state_age_s = self._wall_clock() - state.written_at
        return state.window_prepared_for_close and state_age_s <= OBS_STATE_STALE_AFTER_S

    def _show_window_and_let_it_settle(self) -> None:
        """Show OBS's window from its tray menu, and give it time to appear, so that OBS can be closed."""
        if self._show_window():
            self._sleep(OBS_WINDOW_SETTLE_S)

    def _send_sigint_again(self) -> None:
        """Send OBS SIGINT once more: the unit's stop sent its signal once, and OBS handles every SIGINT it gets."""
        try:
            self._signal_unit(OBS_UNIT, signal.SIGINT)
        except RuntimeError as err:
            # OBS may have exited meanwhile, leaving nothing to signal; the wait for its exit tells.
            LOGGER.warning("could not send OBS SIGINT again: %s", err)

    def _wait_until_obs_unit_stops(self, deadline_s: float) -> bool:
        """Poll until systemd reports the OBS unit as stopped; return whether it did by the deadline."""
        while self._clock() < deadline_s:
            if self._has_obs_unit_stopped():
                return True
            self._sleep(POLL_INTERVAL_S)
        return False

    def _has_obs_unit_stopped(self) -> bool:
        """Return whether systemd reports the OBS unit as stopped; a failed query reads as "not yet"."""
        try:
            return self._unit_state(OBS_UNIT) in STOPPED_UNIT_STATES
        except RuntimeError as err:
            LOGGER.warning("could not ask whether OBS has exited: %s", err)
            return False

    def has_obs_left_its_unit(self) -> bool:
        """Return whether nothing runs in duotape's OBS unit any more; a failed query reads as "not left".

        The unit is started with ``--collect``, so systemd unloads it only once it has stopped and nothing runs in it,
        and then reports it as not found (``systemd_units.is_unit_gone``). Its ActiveState is no answer: systemd gives
        up a stop it cannot finish (it never sends SIGKILL), so the unit reads "failed" while OBS still runs in it
        (``obs_leftover``). The unit holds only the OBS duotape launched, so an OBS the user opened never answers. The
        end of a recording asks it of an OBS the start gave up on and could not close: one that exited later in the
        meeting writes nothing more (``obs_stop.has_the_given_up_obs_stopped_writing_this_recording``).
        """
        try:
            return self._is_unit_gone(OBS_UNIT)
        except (RuntimeError, OSError) as err:
            # Not knowing must never read as an exit: the end would then say nothing of an OBS still open.
            LOGGER.warning("could not ask whether OBS has left its unit: %s", err)
            return False
