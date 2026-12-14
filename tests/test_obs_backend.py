from __future__ import annotations

import json
import logging
import shutil
import signal
from collections.abc import Callable
from pathlib import Path

import pytest

from duotape.config import Settings
from duotape.obs_backend import (
    HEARTBEAT_LOST_ERROR,
    OBS_EXIT_TIMEOUT_S,
    OBS_HIDDEN_EXIT_TIMEOUT_S,
    OBS_STATE_STALE_AFTER_S,
    OBS_UNIT_MARKER_VALUE,
    OBS_UNIT_MARKER_VARIABLE,
    OBS_WINDOW_SETTLE_S,
    POLL_INTERVAL_S,
    ObsBackend,
    ObsRefusedError,
    ObsUnavailableError,
    read_script_state,
)
from duotape.obs_encoder import SOFTWARE_ENCODER, EncoderChoice
from duotape.obs_setup import write_meeting_profile
from duotape.package_data import OBS_CONTROL_SCRIPT
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import UnitError


class FakeObsScript:
    """Plays the Lua control script: every sleep, it answers the latest command through state.json."""

    def __init__(
        self,
        paths: RuntimePaths,
        *,
        loads: bool = True,
        recording_path: str = "/r/obs.mp4",
        load_after_s: float = 0.0,
        records: bool = True,
        refuses_with: str = "",
        stops_with: str = "",
        prepares_window: bool = False,
    ) -> None:
        self.paths = paths
        self.loads = loads
        # True plays a script that gave OBS's hidden window its platform window, so SIGINT closes OBS while hidden.
        self.prepares_window = prepares_window
        # False plays an OBS that takes the command but never records, as with a bad output path.
        self.records = records
        # Non-empty plays a script that refuses the start with this error, without asking OBS to record.
        self.refuses_with = refuses_with
        # Non-empty plays a script that asked OBS to record, then stopped the recording with this error before the
        # start saw it begin.
        self.stops_with = stops_with
        self.load_after_s = load_after_s
        self.recording_path = recording_path
        self.now_s = 0.0
        self.recording = False
        self.commands: list[dict] = []
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now_s

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now_s += seconds
        if not self.loads or self.now_s < self.load_after_s:
            return
        command_file = self.paths.obs_command_file
        seq_handled = 0
        error = ""
        if command_file.exists():
            command = json.loads(command_file.read_text(encoding="utf-8"))
            if not self.commands or self.commands[-1]["seq"] != command["seq"]:
                self.commands.append(command)
            seq_handled = command["seq"]
            is_start_command = command["action"] == "start"
            error = (self.refuses_with or self.stops_with) if is_start_command else ""
            self.recording = is_start_command and self.records and not error
        state = {
            "loaded": True,
            "seq_handled": seq_handled,
            "recording": self.recording,
            "started_by_duotape": self.recording,
            "last_recording": "" if self.recording else self.recording_path,
            "error": error,
            "written_at": int(self.now_s),
            "window_prepared_for_close": self.prepares_window,
        }
        self.paths.obs_state_file.write_text(json.dumps(state), encoding="utf-8")


class FakeUnits:
    def __init__(self) -> None:
        self.started: list[tuple[str, list[str]]] = []
        self.properties_by_unit: dict[str, list[str]] = {}
        self.stopped: list[str] = []
        self.events: list[str] = []
        self.scripted_states: list[str | Exception] = []
        self.signalled: list[str] = []
        # False plays an OBS that ignores the stop's SIGINT while its window is hidden.
        self.closes_while_hidden = True
        # False plays an OBS that ignores every SIGINT.
        self.closes_on_a_second_sigint = True

    def start(self, unit: str, command: list[str], *, properties: list[str] | None = None, **_options: object) -> None:
        self.started.append((unit, command))
        self.properties_by_unit[unit] = list(properties or [])

    def stop(self, unit: str, *, wait: bool) -> None:
        self.stopped.append(unit)
        self.events.append(f"stop {unit}")

    def signal(self, unit: str, signal_to_send: signal.Signals) -> None:
        self.signalled.append(unit)
        self.events.append(f"signal {unit} {signal_to_send.name}")

    def state(self, _unit: str) -> str:
        if self.scripted_states:
            scripted_state = self.scripted_states.pop(0)
            if isinstance(scripted_state, Exception):
                raise scripted_state
            return scripted_state
        if not self.stopped:
            return "active"
        has_closed_on_a_second_sigint = bool(self.signalled) and self.closes_on_a_second_sigint
        return "inactive" if self.closes_while_hidden or has_closed_on_a_second_sigint else "deactivating"


def make_backend(
    tmp_path: Path,
    script: FakeObsScript | None = None,
    *,
    obs_running: bool = False,
    show_window: Callable[[], bool] = lambda: False,
    installation_problem: str | None = None,
    is_obs_running: Callable[[], bool] | None = None,
    close_leftover_obs: Callable[[], bool] = lambda: True,
    is_unit_gone: Callable[[str], bool] = lambda _unit: False,
):
    paths = RuntimePaths(tmp_path)
    paths.obs_dir.mkdir(parents=True, exist_ok=True)
    fake_script = script or FakeObsScript(paths)
    units = FakeUnits()
    backend = ObsBackend(
        paths,
        Settings(recordings_dir=tmp_path / "recordings"),
        obs_config_dir=tmp_path / "obs-studio",
        clock=fake_script.clock,
        sleep=fake_script.sleep,
        wall_clock=fake_script.clock,
        is_obs_running=is_obs_running or (lambda: obs_running),
        installation_problem=lambda: installation_problem,
        setup_complete=lambda: True,
        install_script=lambda: tmp_path / "duotape-control.lua",
        start_unit=units.start,
        stop_unit=units.stop,
        signal_unit=lambda unit, signal_to_send: units.signal(unit, signal_to_send),
        unit_state=units.state,
        is_unit_gone=is_unit_gone,
        show_window=show_window,
        close_leftover_obs=close_leftover_obs,
        environment={},
    )
    return backend, fake_script, units


def test_launch_starts_obs_unit_with_meeting_profile(tmp_path: Path) -> None:
    backend, _script, units = make_backend(tmp_path)
    backend.launch()
    unit, command = units.started[0]
    assert unit == "duotape-obs"
    assert command[:5] == ["obs", "--profile", "Meeting", "--collection", "Meeting"]
    assert "--minimize-to-tray" in command
    assert (tmp_path / "obs" / "heartbeat").exists()


def test_obs_unit_is_stopped_like_its_close_button(tmp_path: Path) -> None:
    # OBS 32 answers SIGTERM with quit(), which destroys its window after libobs has shut down: a segfault on every
    # stop (2026-11-24). SIGINT runs the close button's path, which exits cleanly. Never SIGKILL (Safe Mode).
    backend, _script, units = make_backend(tmp_path)
    backend.launch()
    obs_unit_properties = units.properties_by_unit["duotape-obs"]
    assert "KillSignal=SIGINT" in obs_unit_properties
    assert "SendSIGKILL=no" in obs_unit_properties


def test_obs_unit_is_marked_for_the_control_script(tmp_path: Path) -> None:
    # The control script prepares OBS's hidden window only in duotape's unit; an OBS the user opened is left alone.
    backend, _script, units = make_backend(tmp_path)
    backend.launch()
    obs_unit_marker = f"Environment={OBS_UNIT_MARKER_VARIABLE}={OBS_UNIT_MARKER_VALUE}"
    assert obs_unit_marker in units.properties_by_unit["duotape-obs"]
    control_script = OBS_CONTROL_SCRIPT.read_text(encoding="utf-8")
    assert f'"{OBS_UNIT_MARKER_VARIABLE}"' in control_script
    assert f'"{OBS_UNIT_MARKER_VALUE}"' in control_script


def test_launch_clears_stale_control_files(tmp_path: Path) -> None:
    backend, _script, _units = make_backend(tmp_path)
    stale_command = tmp_path / "obs" / "command.json"
    stale_command.write_text('{"seq": 9, "action": "start"}', encoding="utf-8")
    backend.launch()
    assert not stale_command.exists()


def test_launch_refuses_when_obs_running(tmp_path: Path) -> None:
    backend, _script, units = make_backend(tmp_path, obs_running=True)
    with pytest.raises(ObsUnavailableError, match="already open"):
        backend.launch()
    assert units.started == []


def test_launch_refuses_an_obs_that_cannot_record_for_duotape(tmp_path: Path) -> None:
    too_old = "OBS Studio 30.1.2 is too old: video needs 30.2 or later, for Hybrid MP4"
    backend, _script, units = make_backend(tmp_path, installation_problem=too_old)
    with pytest.raises(ObsUnavailableError, match="30.1.2"):
        backend.launch()
    assert units.started == []


def test_wait_until_ready_times_out_with_reason(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path)
    backend, script, _units = make_backend(tmp_path, FakeObsScript(paths, loads=False))
    backend.launch()
    with pytest.raises(ObsUnavailableError, match="did not load its control script"):
        backend.wait_until_ready(timeout_s=20)
    assert script.now_s >= 20


def test_start_recording_waits_for_seq_and_recording(tmp_path: Path) -> None:
    backend, script, _units = make_backend(tmp_path)
    backend.launch()
    backend.wait_until_ready()
    backend.start_recording("alsa_output.x.monitor", "alsa_input.y")
    assert script.commands[-1] == {
        "seq": 1,
        "action": "start",
        "desktop_device": "alsa_output.x.monitor",
        "mic_device": "alsa_input.y",
    }
    script_state = read_script_state(tmp_path / "obs" / "state.json")
    assert script_state is not None
    assert script_state.recording


def test_stop_returns_last_recording_path(tmp_path: Path) -> None:
    backend, script, _units = make_backend(tmp_path)
    backend.launch()
    backend.wait_until_ready()
    backend.start_recording("a.monitor", "b")
    assert backend.stop_recording() == Path("/r/obs.mp4")
    assert [command["seq"] for command in script.commands] == [1, 2]


def test_shutdown_stops_unit_only_when_launched(tmp_path: Path) -> None:
    backend, _script, units = make_backend(tmp_path)
    assert backend.shutdown() is True
    assert units.stopped == []
    backend.launch()
    assert backend.shutdown() is True
    assert units.stopped == ["duotape-obs"]


def test_read_script_state_missing_or_malformed(tmp_path: Path) -> None:
    assert read_script_state(tmp_path / "absent.json") is None
    malformed_state = tmp_path / "state.json"
    malformed_state.write_text("{", encoding="utf-8")
    assert read_script_state(malformed_state) is None


def test_heartbeat_stays_fresh_during_a_slow_obs_start(tmp_path: Path) -> None:
    paths = RuntimePaths(tmp_path)
    backend, script, _units = make_backend(tmp_path, FakeObsScript(paths, load_after_s=18))
    backend.launch()
    backend.wait_until_ready()
    backend.start_recording("a.monitor", "b")
    heartbeat_s = int((tmp_path / "obs" / "heartbeat").read_text(encoding="utf-8"))
    assert heartbeat_s >= int(script.now_s) - 1


def test_shutdown_shows_the_hidden_window_before_stopping_obs(tmp_path: Path) -> None:
    # OBS 32.1 ignores close requests while hidden in the tray (2026-11-24); once shown, SIGINT closes it cleanly.
    # No control script has reported here, so nothing vouches that OBS closes while hidden.
    events: list[str] = []

    def show_window() -> bool:
        events.append("show window")
        return True

    backend, _script, units = make_backend(tmp_path, show_window=show_window)
    units.events = events
    backend.launch()
    assert backend.shutdown() is True
    assert events == ["show window", "stop duotape-obs"]


def test_shutdown_stops_obs_when_its_window_cannot_be_shown(tmp_path: Path) -> None:
    backend, _script, units = make_backend(tmp_path, show_window=lambda: False)
    backend.launch()
    assert backend.shutdown() is True
    assert units.stopped == ["duotape-obs"]


def systemctl_timeout() -> UnitError:
    return UnitError("systemctl --user show did not finish within 15 s")


def test_shutdown_keeps_polling_when_the_state_query_fails(tmp_path: Path) -> None:
    # The supervisor's stop sequence calls this; one slow systemctl must not abort the rest of the stop.
    backend, _script, units = make_backend(tmp_path)
    backend.launch()
    units.scripted_states = [systemctl_timeout(), "deactivating"]
    assert backend.shutdown() is True
    assert units.scripted_states == []


def test_shutdown_reports_obs_as_open_when_the_state_query_keeps_failing(tmp_path: Path) -> None:
    backend, _script, units = make_backend(tmp_path)
    backend.launch()
    polls_until_the_deadline = int(OBS_EXIT_TIMEOUT_S / POLL_INTERVAL_S)
    units.scripted_states = [systemctl_timeout() for _poll in range(2 * polls_until_the_deadline)]
    assert backend.shutdown() is False


@pytest.mark.parametrize(
    ("unit_state", "is_unit_gone", "has_left"),
    [("failed", False, False), ("active", False, False), ("inactive", True, True)],
    ids=["failed-but-still-loaded", "running", "unloaded"],
)
def test_obs_has_left_its_unit_only_once_systemd_unloaded_it(
    tmp_path: Path, unit_state: str, is_unit_gone: bool, has_left: bool
) -> None:
    # systemd gives up a stop it cannot finish (it never sends SIGKILL), so the unit reads "failed" while OBS still
    # runs in it: only an unloaded unit (it is started with --collect) holds nothing any more.
    backend, _script, units = make_backend(tmp_path, is_unit_gone=lambda _unit: is_unit_gone)
    units.scripted_states = [unit_state]
    assert backend.has_obs_left_its_unit() is has_left


@pytest.mark.parametrize(
    "query_failure",
    [systemctl_timeout(), OSError("fork failed: Resource temporarily unavailable")],
    ids=["systemctl-failed", "systemctl-could-not-be-run"],
)
def test_a_failed_query_reads_as_obs_not_having_left_its_unit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, query_failure: Exception
) -> None:
    def is_unit_gone_that_fails(_unit: str) -> bool:
        raise query_failure

    backend, _script, _units = make_backend(tmp_path, is_unit_gone=is_unit_gone_that_fails)
    with caplog.at_level(logging.WARNING):
        assert backend.has_obs_left_its_unit() is False
    assert "could not ask whether OBS has left its unit" in caplog.text


def test_stop_recording_returns_none_when_the_command_cannot_be_written(tmp_path: Path) -> None:
    backend, _script, _units = make_backend(tmp_path)
    backend.launch()
    backend.wait_until_ready()
    backend.start_recording("a.monitor", "b")
    shutil.rmtree(tmp_path / "obs")
    assert backend.stop_recording() is None


def test_launch_reports_unwritable_control_files_as_video_unavailable(tmp_path: Path) -> None:
    backend, _script, units = make_backend(tmp_path)
    shutil.rmtree(tmp_path / "obs")
    with pytest.raises(ObsUnavailableError, match="control files"):
        backend.launch()
    assert units.started == []


def test_start_recording_reports_unwritable_control_files_as_video_unavailable(tmp_path: Path) -> None:
    backend, _script, _units = make_backend(tmp_path)
    backend.launch()
    backend.wait_until_ready()
    shutil.rmtree(tmp_path / "obs")
    with pytest.raises(ObsUnavailableError, match="control files"):
        backend.start_recording("a.monitor", "b")


def test_launch_closes_the_obs_an_earlier_recording_left_open_first(tmp_path: Path) -> None:
    # The last session could not close its OBS (its supervisor was stopped by force, say); that one is no reason to
    # go audio-only, so it is closed before OBS is looked for.
    checks: list[str] = []

    def close_leftover_obs() -> bool:
        checks.append("close the leftover")
        return True

    def is_obs_running() -> bool:
        checks.append("look for another OBS")
        return False

    backend, _script, units = make_backend(
        tmp_path, close_leftover_obs=close_leftover_obs, is_obs_running=is_obs_running
    )
    backend.launch()
    assert checks == ["close the leftover", "look for another OBS"]
    assert units.started


def test_the_leftover_obs_can_be_closed_without_launching_obs(tmp_path: Path) -> None:
    # An audio-only start closes it too: a hidden OBS holds a microphone, which looks like a call to the guard.
    backend, _script, units = make_backend(tmp_path, close_leftover_obs=lambda: False)
    assert backend.close_leftover() is False
    assert not units.started


def test_launch_goes_audio_only_when_the_leftover_obs_cannot_be_closed(tmp_path: Path) -> None:
    backend, _script, units = make_backend(tmp_path, close_leftover_obs=lambda: False)
    with pytest.raises(ObsUnavailableError, match="last recording"):
        backend.launch()
    assert not units.started


def test_launch_refuses_a_profile_that_saves_to_a_missing_folder(tmp_path: Path) -> None:
    # OBS would refuse to record ("bad output path"), and only its own log would say why.
    missing_folder = tmp_path / "unplugged drive"
    write_meeting_profile(
        tmp_path / "obs-studio", Settings(recordings_dir=missing_folder), EncoderChoice(SOFTWARE_ENCODER, None)
    )
    backend, _script, units = make_backend(tmp_path)
    with pytest.raises(ObsUnavailableError, match=f"saves its recordings to {missing_folder}, which does not exist"):
        backend.launch()
    assert units.started == []


def test_a_recording_that_never_starts_points_to_obs_log(tmp_path: Path) -> None:
    backend, _script, _units = make_backend(tmp_path, FakeObsScript(RuntimePaths(tmp_path), records=False))
    backend.launch()
    backend.wait_until_ready()
    obs_log_dir = tmp_path / "obs-studio" / "logs"
    with pytest.raises(ObsUnavailableError) as raised:
        backend.start_recording("alsa_output.x.monitor", "alsa_input.y")
    assert str(raised.value) == f"OBS did not start recording within 10 s; OBS's log is in {obs_log_dir}"
    # OBS was asked to record and may begin late, so a timeout is never taken for a refusal.
    assert not isinstance(raised.value, ObsRefusedError)


# What the control script reports when OBS was recording already as the start came (duotape-control.lua).
OBS_ALREADY_RECORDING_ERROR = "OBS was already recording"


def test_a_reported_error_raises_a_refusal(tmp_path: Path) -> None:
    # The control script reports an error only when it did not ask OBS to record, so nothing of this recording exists.
    script = FakeObsScript(RuntimePaths(tmp_path), refuses_with=OBS_ALREADY_RECORDING_ERROR)
    backend, _script, _units = make_backend(tmp_path, script)
    backend.launch()
    backend.wait_until_ready()
    with pytest.raises(ObsRefusedError) as raised:
        backend.start_recording("alsa_output.x.monitor", "alsa_input.y")
    assert str(raised.value) == f"OBS refused to record: {OBS_ALREADY_RECORDING_ERROR}"
    assert isinstance(raised.value, ObsUnavailableError)  # the video is unavailable, as for any other reason


def test_a_recording_stopped_for_a_lost_heartbeat_is_not_a_refusal(tmp_path: Path) -> None:
    # The control script asked OBS to record, then stopped it once no heartbeat came: OBS began, so a short video may
    # exist, and the start gives OBS up as after a timeout.
    script = FakeObsScript(RuntimePaths(tmp_path), stops_with=HEARTBEAT_LOST_ERROR)
    backend, _script, _units = make_backend(tmp_path, script)
    backend.launch()
    backend.wait_until_ready()
    with pytest.raises(ObsUnavailableError) as raised:
        backend.start_recording("alsa_output.x.monitor", "alsa_input.y")
    assert str(raised.value) == f"OBS refused to record: {HEARTBEAT_LOST_ERROR}"
    assert not isinstance(raised.value, ObsRefusedError)


def test_the_heartbeat_lost_error_is_the_control_scripts() -> None:
    assert f'last_error = "{HEARTBEAT_LOST_ERROR}"' in OBS_CONTROL_SCRIPT.read_text(encoding="utf-8")


def record_window_shows(events: list[str], script: FakeObsScript, shown_at_s: list[float]) -> Callable[[], bool]:
    """Return a ``show_window`` that notes each show, and when it came, and shows OBS's window."""

    def show_window() -> bool:
        events.append("show window")
        shown_at_s.append(script.now_s)
        return True

    return show_window


def make_reporting_backend(tmp_path: Path, *, prepares_window: bool):
    """Return a launched backend whose control script has reported in, and the events and times of the stop."""
    script = FakeObsScript(RuntimePaths(tmp_path), prepares_window=prepares_window)
    events: list[str] = []
    shown_at_s: list[float] = []
    backend, _script, units = make_backend(
        tmp_path, script, show_window=record_window_shows(events, script, shown_at_s)
    )
    units.events = events
    backend.launch()
    backend.wait_until_ready()
    return backend, script, units, events, shown_at_s


def test_a_prepared_window_lets_obs_close_without_being_shown(tmp_path: Path) -> None:
    # The control script gave OBS's never-shown window its platform window, so the stop's SIGINT reaches OBS's close
    # (obsproject/obs-studio#13494): no window flashes, and nothing waits for one to settle.
    backend, script, _units, events, _shown_at_s = make_reporting_backend(tmp_path, prepares_window=True)
    assert backend.shutdown() is True
    assert events == ["stop duotape-obs"]
    assert OBS_WINDOW_SETTLE_S not in script.sleeps


def test_obs_that_stays_open_with_its_window_prepared_is_shown_then_signalled_again(tmp_path: Path) -> None:
    # Should the prepared window not be enough, the stop falls back to showing it: OBS handles every SIGINT, and the
    # unit's stop sends only one, so the second is sent to the unit.
    backend, script, units, events, shown_at_s = make_reporting_backend(tmp_path, prepares_window=True)
    units.closes_while_hidden = False
    stopped_at_s = script.now_s
    assert backend.shutdown() is True
    assert events == ["stop duotape-obs", "show window", "signal duotape-obs SIGINT"]
    assert shown_at_s[0] >= stopped_at_s + OBS_HIDDEN_EXIT_TIMEOUT_S
    assert OBS_WINDOW_SETTLE_S in script.sleeps


def test_obs_that_stays_open_with_its_window_prepared_is_waited_for_no_longer(tmp_path: Path) -> None:
    # systemd gives up on the unit's stop OBS_EXIT_TIMEOUT_S after it began, so the wait ends then too, as without a
    # prepared window.
    backend, script, units, _events, _shown_at_s = make_reporting_backend(tmp_path, prepares_window=True)
    units.closes_while_hidden = False
    units.closes_on_a_second_sigint = False
    stopped_at_s = script.now_s
    assert backend.shutdown() is False
    assert script.now_s - stopped_at_s <= OBS_EXIT_TIMEOUT_S + POLL_INTERVAL_S


def test_obs_that_exits_as_its_window_is_shown_counts_as_closed(tmp_path: Path) -> None:
    # Once OBS has exited, systemd refuses the second SIGINT; the stop still sees OBS gone.
    backend, _script, units, _events, _shown_at_s = make_reporting_backend(tmp_path, prepares_window=True)
    units.closes_while_hidden = False

    def refuse_as_obs_has_exited(unit: str, signal_to_send: signal.Signals) -> None:
        units.closes_while_hidden = True
        raise UnitError(f"could not signal {unit}: No main process to kill")

    units.signal = refuse_as_obs_has_exited
    assert backend.shutdown() is True


def test_a_report_without_a_prepared_window_shows_the_window_first(tmp_path: Path) -> None:
    # An older control script, a failed call inside OBS, or an OBS outside duotape's unit: the stop is as before.
    backend, _script, units, events, _shown_at_s = make_reporting_backend(tmp_path, prepares_window=False)
    assert backend.shutdown() is True
    assert events == ["show window", "stop duotape-obs"]
    assert units.signalled == []


def test_a_stale_report_of_a_prepared_window_shows_the_window_first(tmp_path: Path) -> None:
    # A report that has not been rewritten for a while says nothing of the OBS that runs now.
    backend, script, units, events, _shown_at_s = make_reporting_backend(tmp_path, prepares_window=True)
    stale_state = json.loads(RuntimePaths(tmp_path).obs_state_file.read_text(encoding="utf-8"))
    script.now_s = stale_state["written_at"] + OBS_STATE_STALE_AFTER_S + 1
    assert backend.shutdown() is True
    assert events == ["show window", "stop duotape-obs"]
    assert units.signalled == []


def test_the_report_of_a_prepared_window_is_read(tmp_path: Path) -> None:
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"loaded": True, "window_prepared_for_close": True}), encoding="utf-8")
    state = read_script_state(state_file)
    assert state is not None
    assert state.window_prepared_for_close is True
    # A control script from before the prepared window does not write it.
    state_file.write_text(json.dumps({"loaded": True}), encoding="utf-8")
    state = read_script_state(state_file)
    assert state is not None
    assert state.window_prepared_for_close is False
