"""Checks run before a recording starts (and by ``duotape doctor``): tools, disk space, OBS readiness."""

from __future__ import annotations

import shutil
from collections.abc import Callable, Sequence
from pathlib import Path

from duotape.config import Settings
from duotape.obs_installation import installation_problem, is_obs_running
from duotape.obs_setup import default_obs_config_dir, is_meeting_setup_complete, obs_recordings_dir_problem

REQUIRED_TOOLS = ("ffmpeg", "ffprobe", "pw-dump", "systemd-run", "systemctl")
MIN_FREE_SPACE_VIDEO_GB = 20
MIN_FREE_SPACE_AUDIO_GB = 2
BYTES_PER_GB = 1024**3
# Why video cannot be recorded now; the OBS backend refuses to start with the same words.
OBS_NOT_SET_UP_PROBLEM = "OBS is not set up for duotape — run 'duotape setup-obs'"
OBS_ALREADY_OPEN_PROBLEM = "OBS is already open — close it to record video"


def missing_tools(
    tools: Sequence[str] = REQUIRED_TOOLS, which: Callable[[str], str | None] = shutil.which
) -> list[str]:
    """Return the required command-line tools that are not on ``PATH``."""
    return [tool for tool in tools if which(tool) is None]


def free_space_gb(path: Path) -> int:
    """Return the free space, in whole GB, of the filesystem a (possibly not yet created) folder will live on."""
    existing_path = path
    while not existing_path.exists() and existing_path != existing_path.parent:
        existing_path = existing_path.parent
    return shutil.disk_usage(existing_path).free // BYTES_PER_GB


def video_unavailable_reason(
    settings: Settings,
    *,
    installation_problem: Callable[[], str | None] = installation_problem,
    setup_complete: Callable[[], bool] | None = None,
    obs_running: Callable[[], bool] = is_obs_running,
    recordings_dir_problem: Callable[[], str | None] | None = None,
) -> str | None:
    """Return why video cannot be recorded right now, or None when OBS is ready.

    Parameters
    ----------
    settings
        The OBS profile and collection names.
    installation_problem
        Says why the installed OBS cannot record for duotape: missing, sandboxed or too old (replaced in tests).
    setup_complete
        Reports whether ``duotape setup-obs`` has run (replaced in tests).
    obs_running
        Reports whether OBS is already open (replaced in tests).
    recordings_dir_problem
        Says why OBS cannot save to the Meeting profile's folder (replaced in tests).

    Returns
    -------
    str | None
        A reason the user can act on, or None.
    """
    obs_problem = installation_problem()
    if obs_problem is not None:
        return obs_problem
    is_set_up = setup_complete() if setup_complete else is_meeting_setup_complete(default_obs_config_dir(), settings)
    if not is_set_up:
        return OBS_NOT_SET_UP_PROBLEM
    if recordings_dir_problem is None:
        folder_problem = obs_recordings_dir_problem(default_obs_config_dir(), settings)
    else:
        folder_problem = recordings_dir_problem()
    if folder_problem is not None:
        return folder_problem
    if obs_running():
        return OBS_ALREADY_OPEN_PROBLEM
    return None
