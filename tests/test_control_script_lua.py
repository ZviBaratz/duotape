"""The OBS control script, run under luajit against a stub ``obslua`` (``tests/lua/``).

OBS runs its scripts in LuaJIT. The spec loads the real ``duotape-control.lua`` with a clock it moves, and checks the
fail-closed stop among the rest. Its last test carries out a command that duotape's backend wrote here, and leaves a
``state.json`` that the backend's reader must understand, so both sides of the file format are tested together.
Without ``luajit`` this skips; CI installs it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

from duotape.config import Settings
from duotape.obs_backend import (
    OBS_UNIT_MARKER_VALUE,
    OBS_UNIT_MARKER_VARIABLE,
    ObsBackend,
    ObsUnavailableError,
    read_script_state,
)
from duotape.package_data import OBS_CONTROL_SCRIPT
from duotape.runtime_paths import RuntimePaths

SPEC_FILE = Path(__file__).parent / "lua" / "control_script_spec.lua"
LUAJIT = shutil.which("luajit")
LUA_RUN_TIMEOUT_S = 60
BACKEND_EPOCH_S = 1796000000
# Device names as PipeWire gives them; the microphone's has a non-ASCII letter, which json.dumps escapes.
DESKTOP_DEVICE = "alsa_output.pci-0000_00_1f.3.analog-stereo.monitor"
MICROPHONE_DEVICE = "alsa_input.usb-Röde_NT-USB-00.mono-fallback"
LAST_LUA_TEST_LINE = "ok      a command written by duotape's backend is carried out"

pytestmark = pytest.mark.skipif(LUAJIT is None, reason="luajit is not installed")


def write_backend_start_command(backend_paths: RuntimePaths, obs_config_dir: Path) -> None:
    """Have duotape's backend write a heartbeat and a start command, as it does to start a recording."""
    backend_paths.obs_dir.mkdir(parents=True)
    backend = ObsBackend(
        backend_paths,
        Settings(),
        clock=lambda: 0.0,
        sleep=lambda _seconds: None,
        wall_clock=lambda: BACKEND_EPOCH_S,
        environment={},
        obs_config_dir=obs_config_dir,
    )
    # No OBS answers here, so the wait ends at once; the heartbeat and the command are written before it.
    with pytest.raises(ObsUnavailableError):
        backend.start_recording(DESKTOP_DEVICE, MICROPHONE_DEVICE, timeout_s=0)


def test_the_control_script_passes_its_lua_tests(tmp_path: Path) -> None:
    backend_paths = RuntimePaths(tmp_path / "backend" / "duotape")
    write_backend_start_command(backend_paths, tmp_path / "obs-studio")
    runtime_dir = tmp_path / "runtime"
    script_paths = RuntimePaths(runtime_dir / "duotape")
    script_paths.obs_dir.mkdir(parents=True)
    spec_command = [
        str(LUAJIT),
        str(SPEC_FILE),
        str(OBS_CONTROL_SCRIPT),
        str(backend_paths.obs_command_file),
        str(backend_paths.obs_heartbeat_file),
        OBS_UNIT_MARKER_VARIABLE,
        OBS_UNIT_MARKER_VALUE,
    ]
    # The spec sets the unit's marker itself, for the tests that run OBS as duotape's unit does.
    spec_environment = {name: value for name, value in os.environ.items() if name != OBS_UNIT_MARKER_VARIABLE}
    completed = subprocess.run(
        spec_command,
        env={**spec_environment, "XDG_RUNTIME_DIR": str(runtime_dir)},
        capture_output=True,
        text=True,
        timeout=LUA_RUN_TIMEOUT_S,
        check=False,
    )
    spec_output = completed.stdout + completed.stderr
    assert completed.returncode == 0, spec_output
    assert LAST_LUA_TEST_LINE in completed.stdout.splitlines(), spec_output
    state = read_script_state(script_paths.obs_state_file)
    assert state is not None
    assert (
        state.loaded,
        state.seq_handled,
        state.recording,
        state.started_by_duotape,
        state.error,
        state.window_prepared_for_close,
    ) == (True, 1, True, True, "", True)
