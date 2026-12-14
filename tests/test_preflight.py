from __future__ import annotations

from pathlib import Path

import pytest

from duotape.config import Settings
from duotape.obs_encoder import SOFTWARE_ENCODER, EncoderChoice
from duotape.obs_setup import write_meeting_profile
from duotape.preflight import free_space_gb, missing_tools, video_unavailable_reason


def test_a_recording_does_not_need_wpctl() -> None:
    # duotape no longer changes profiles or default devices, so nothing in a recording runs wpctl.
    assert missing_tools(which=lambda tool: None if tool == "wpctl" else f"/usr/bin/{tool}") == []


def test_missing_tools_lists_only_absent() -> None:
    installed = {"ffmpeg": "/usr/bin/ffmpeg"}
    assert missing_tools(("ffmpeg", "wpctl"), which=installed.get) == ["wpctl"]


def test_free_space_of_a_folder_that_does_not_exist_yet(tmp_path: Path) -> None:
    assert free_space_gb(tmp_path / "not" / "yet") == free_space_gb(tmp_path)


def test_video_is_unavailable_while_obs_is_unusable_not_set_up_or_open() -> None:
    settings = Settings()
    installation_problem = "OBS Studio 30.1.2 is too old"
    unusable_obs = video_unavailable_reason(
        settings,
        installation_problem=lambda: installation_problem,
        setup_complete=lambda: True,
        obs_running=lambda: False,
    )
    assert unusable_obs == installation_problem
    with_obs = {
        "installation_problem": lambda: None,
        "obs_running": lambda: False,
        "recordings_dir_problem": lambda: None,
    }
    not_set_up = video_unavailable_reason(settings, setup_complete=lambda: False, **with_obs)
    assert not_set_up is not None and "setup-obs" in not_set_up
    assert video_unavailable_reason(settings, setup_complete=lambda: True, **with_obs) is None
    already_open = video_unavailable_reason(
        settings,
        installation_problem=lambda: None,
        setup_complete=lambda: True,
        obs_running=lambda: True,
        recordings_dir_problem=lambda: None,
    )
    assert already_open is not None and "already open" in already_open


def test_a_missing_obs_recordings_folder_is_why_video_is_unavailable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    missing_folder = tmp_path / "unplugged drive"
    obs_config_dir = tmp_path / "config" / "obs-studio"
    write_meeting_profile(
        obs_config_dir, Settings(recordings_dir=missing_folder), EncoderChoice(SOFTWARE_ENCODER, None)
    )
    reason = video_unavailable_reason(
        Settings(recordings_dir=tmp_path / "recordings"),
        installation_problem=lambda: None,
        setup_complete=lambda: True,
        obs_running=lambda: False,
    )
    assert reason is not None and f"saves its recordings to {missing_folder}, which does not exist" in reason
