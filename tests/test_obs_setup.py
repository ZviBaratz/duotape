from __future__ import annotations

import configparser
import hashlib
import json
from collections.abc import Callable
from pathlib import Path

import pytest

from duotape.config import Settings
from duotape.obs_collection import write_meeting_collection
from duotape.obs_encoder import SOFTWARE_ENCODER, VAAPI_ENCODER, EncoderChoice
from duotape.obs_setup import (
    is_meeting_setup_complete,
    obs_recordings_dir_problem,
    packaged_control_script,
    profile_dir,
    read_profile_encoder,
    read_profile_recordings_dir,
    run_setup,
    video_default_hint,
    write_meeting_profile,
)

SCRIPT_PATH = Path("/data/duotape/obs/duotape-control.lua")
SOFTWARE_CHOICE = EncoderChoice(SOFTWARE_ENCODER, None)
GPU_CHOICE = EncoderChoice(VAAPI_ENCODER, Path("/dev/dri/renderD129"))


@pytest.fixture
def obs_config_dir(tmp_path: Path) -> Path:
    config_dir = tmp_path / "obs-studio"
    scenes_dir = config_dir / "basic" / "scenes"
    scenes_dir.mkdir(parents=True)
    other_profile = config_dir / "basic" / "profiles" / "Streaming"
    other_profile.mkdir(parents=True)
    (other_profile / "basic.ini").write_text("[General]\nName=Streaming\n", encoding="utf-8")
    (scenes_dir / "Streaming.json").write_text('{"name": "Streaming"}', encoding="utf-8")
    user_settings = "[General]\nFirstRun=true\n\n[Basic]\nProfile=Streaming\nSceneCollection=Streaming\n"
    (config_dir / "user.ini").write_text(user_settings, encoding="utf-8")
    return config_dir


def read_ini(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]
    parser.read(path, encoding="utf-8")
    return parser


def test_the_meeting_profile_records_with_the_software_encoder_settings(obs_config_dir: Path) -> None:
    write_meeting_profile(obs_config_dir, Settings(), SOFTWARE_CHOICE)
    profile = read_ini(obs_config_dir / "basic" / "profiles" / "Meeting" / "basic.ini")
    assert profile["AdvOut"]["RecEncoder"] == "obs_x264"
    assert profile["AdvOut"]["RecFormat2"] == "hybrid_mp4"
    assert profile["Video"]["AutoRemux"] == "false"
    assert profile["AdvOut"]["RecTracks"] == "7"
    assert profile["AdvOut"]["RecFilePath"] == str(Settings().recordings_dir)
    assert profile["General"]["Name"] == "Meeting"
    encoder_settings = json.loads((obs_config_dir / "basic/profiles/Meeting/recordEncoder.json").read_text())
    assert encoder_settings == {"rate_control": "CBR", "bitrate": 6000, "keyint_sec": 2}


def test_a_gpu_profile_names_the_render_node_that_passed_the_test(obs_config_dir: Path) -> None:
    write_meeting_profile(obs_config_dir, Settings(), GPU_CHOICE)
    profile = read_ini(obs_config_dir / "basic" / "profiles" / "Meeting" / "basic.ini")
    assert profile["AdvOut"]["RecEncoder"] == "ffmpeg_vaapi_tex"
    encoder_settings = json.loads((obs_config_dir / "basic/profiles/Meeting/recordEncoder.json").read_text())
    assert encoder_settings["vaapi_device"] == "/dev/dri/renderD129"


@pytest.mark.parametrize("choice", [SOFTWARE_CHOICE, GPU_CHOICE])
def test_the_profiles_encoder_is_read_back(obs_config_dir: Path, choice: EncoderChoice) -> None:
    write_meeting_profile(obs_config_dir, Settings(), choice)
    assert read_profile_encoder(obs_config_dir, Settings()) == choice


def test_a_profile_from_before_the_test_encode_has_no_device(obs_config_dir: Path) -> None:
    # Profiles written before this change chose VAAPI whenever renderD128 existed, and named no device.
    write_meeting_profile(obs_config_dir, Settings(), GPU_CHOICE)
    encoder_file = obs_config_dir / "basic/profiles/Meeting/recordEncoder.json"
    encoder_file.write_text('{"rate_control": "CBR", "bitrate": 6000, "keyint_sec": 2}', encoding="utf-8")
    assert read_profile_encoder(obs_config_dir, Settings()) == EncoderChoice(VAAPI_ENCODER, None)


def test_no_profile_has_no_encoder(obs_config_dir: Path) -> None:
    assert read_profile_encoder(obs_config_dir, Settings()) is None


def test_setup_says_which_encoder_it_chose(obs_config_dir: Path, tmp_path: Path, capsys) -> None:
    run_setup(
        Settings(),
        obs_config_dir=obs_config_dir,
        find_installation_problem=lambda: None,
        is_obs_running=lambda: False,
        script_home=tmp_path / "data",
        choose_encoder=lambda: SOFTWARE_CHOICE,
    )
    assert "no GPU passed a test H.264 encode" in capsys.readouterr().out


def read_collection(obs_config_dir: Path) -> dict:
    return json.loads((obs_config_dir / "basic/scenes/Meeting.json").read_text(encoding="utf-8"))


def test_the_collection_needs_no_default_collection_from_obs(tmp_path: Path) -> None:
    # It used to be copied from OBS's Untitled.json: "open and close OBS once first", or a crash when that file was
    # renamed, translated or edited.
    obs_config_dir = tmp_path / "never-opened"
    write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    assert read_collection(obs_config_dir)["name"] == "Meeting"


def test_an_edited_default_collection_is_neither_read_nor_touched(obs_config_dir: Path) -> None:
    default_collection = obs_config_dir / "basic/scenes/Untitled.json"
    default_collection.write_text('{"name": "Unbenannt", "sources": []}', encoding="utf-8")
    write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    assert default_collection.read_text(encoding="utf-8") == '{"name": "Unbenannt", "sources": []}'


def test_the_collection_holds_the_scene_the_screen_and_the_script(obs_config_dir: Path) -> None:
    write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    collection = read_collection(obs_config_dir)
    assert collection["modules"]["scripts-tool"] == [{"path": str(SCRIPT_PATH), "settings": {}}]
    scene, screen = collection["sources"]
    assert (scene["id"], scene["name"], screen["id"]) == ("scene", "Meeting", "pipewire-screen-capture-source")
    assert [item["source_uuid"] for item in scene["settings"]["items"]] == [screen["uuid"]]
    assert collection["scene_order"] == [{"name": "Meeting"}]
    assert collection["current_scene"] == collection["current_program_scene"] == "Meeting"


@pytest.mark.parametrize(
    ("device_key", "source_id", "track_mask"),
    [("DesktopAudioDevice1", "pulse_output_capture", 5), ("AuxAudioDevice1", "pulse_input_capture", 3)],
)
def test_the_audio_sources_record_on_their_tracks(
    obs_config_dir: Path, device_key: str, source_id: str, track_mask: int
) -> None:
    # Track 1 is the mix; the microphone also goes to track 2, desktop audio to track 3.
    write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    audio_source = read_collection(obs_config_dir)[device_key]
    assert (audio_source["id"], audio_source["mixers"], audio_source["settings"]) == (
        source_id,
        track_mask,
        {"device_id": "default"},
    )
    # Written out, not left to OBS's defaults for a missing key.
    assert (audio_source["volume"], audio_source["enabled"], audio_source["muted"]) == (1.0, True, False)


def backups(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.rglob("*.bak"))


def test_running_setup_again_unchanged_leaves_no_backup(obs_config_dir: Path) -> None:
    # Every run used to leave a timestamped copy of basic.ini and of the collection.
    for _run in range(2):
        write_meeting_profile(obs_config_dir, Settings(), GPU_CHOICE)
        write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    assert backups(obs_config_dir) == []


def test_a_changed_encoder_file_is_backed_up(obs_config_dir: Path) -> None:
    write_meeting_profile(obs_config_dir, Settings(), SOFTWARE_CHOICE)
    encoder_file = obs_config_dir / "basic/profiles/Meeting/recordEncoder.json"
    software_settings = encoder_file.read_text(encoding="utf-8")
    write_meeting_profile(obs_config_dir, Settings(), GPU_CHOICE)
    # basic.ini names the encoder too, so it is backed up as well.
    (backup_name,) = (name for name in backups(obs_config_dir) if name.startswith("recordEncoder.json."))
    assert (encoder_file.parent / backup_name).read_text(encoding="utf-8") == software_settings


def test_a_changed_profile_is_backed_up(obs_config_dir: Path, tmp_path: Path) -> None:
    write_meeting_profile(obs_config_dir, Settings(), GPU_CHOICE)
    write_meeting_profile(obs_config_dir, Settings(recordings_dir=tmp_path / "elsewhere"), GPU_CHOICE)
    assert [name.split(".")[0] for name in backups(obs_config_dir)] == ["basic"]


def test_setup_complete_detects_registration(obs_config_dir: Path) -> None:
    settings = Settings()
    assert not is_meeting_setup_complete(obs_config_dir, settings)
    write_meeting_profile(obs_config_dir, settings, SOFTWARE_CHOICE)
    write_meeting_collection(obs_config_dir, settings, SCRIPT_PATH)
    assert is_meeting_setup_complete(obs_config_dir, settings)


def fingerprint(directory: Path) -> dict[str, str]:
    return {
        str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(directory.rglob("*"))
        if path.is_file()
    }


def test_setup_leaves_existing_obs_files_untouched(obs_config_dir: Path, tmp_path: Path) -> None:
    before = fingerprint(obs_config_dir)
    exit_code = run_setup(
        Settings(),
        obs_config_dir=obs_config_dir,
        find_installation_problem=lambda: None,
        is_obs_running=lambda: False,
        script_home=tmp_path / "data",
        choose_encoder=lambda: SOFTWARE_CHOICE,
    )
    assert exit_code == 0
    after = fingerprint(obs_config_dir)
    assert {name: after.get(name) for name in before} == before
    assert (tmp_path / "data" / "duotape-control.lua").read_bytes() == packaged_control_script().read_bytes()


def test_setup_refuses_while_obs_runs(obs_config_dir: Path, tmp_path: Path) -> None:
    exit_code = run_setup(
        Settings(),
        obs_config_dir=obs_config_dir,
        find_installation_problem=lambda: None,
        is_obs_running=lambda: True,
        script_home=tmp_path / "data",
        choose_encoder=lambda: SOFTWARE_CHOICE,
    )
    assert exit_code == 1
    assert not (obs_config_dir / "basic/profiles/Meeting").exists()


def screen_capture_settings(obs_config_dir: Path) -> dict:
    collection = json.loads((obs_config_dir / "basic/scenes/Meeting.json").read_text(encoding="utf-8"))
    screen_source = next(source for source in collection["sources"] if source["id"] == "pipewire-screen-capture-source")
    return screen_source["settings"]


def test_rewriting_the_collection_keeps_the_chosen_screen(obs_config_dir: Path) -> None:
    # OBS saves the screen picked in GNOME's dialog as a restore token; re-running setup (as changing the recordings
    # folder requires) dropped it and brought the dialog back (2026-11-24).
    write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    collection_file = obs_config_dir / "basic/scenes/Meeting.json"
    collection = json.loads(collection_file.read_text(encoding="utf-8"))
    screen_source = next(source for source in collection["sources"] if source["id"] == "pipewire-screen-capture-source")
    screen_source["settings"]["RestoreToken"] = "token-from-the-portal"
    collection_file.write_text(json.dumps(collection), encoding="utf-8")
    write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    assert screen_capture_settings(obs_config_dir)["RestoreToken"] == "token-from-the-portal"


def test_a_malformed_existing_collection_is_replaced(obs_config_dir: Path) -> None:
    collection_file = obs_config_dir / "basic/scenes/Meeting.json"
    collection_file.write_text("{not json", encoding="utf-8")
    write_meeting_collection(obs_config_dir, Settings(), SCRIPT_PATH)
    assert "RestoreToken" not in screen_capture_settings(obs_config_dir)


def run_setup_with(
    obs_config_dir: Path,
    tmp_path: Path,
    *,
    is_obs_running: Callable[[], bool] = lambda: False,
    choose_encoder: Callable[[], EncoderChoice] = lambda: SOFTWARE_CHOICE,
) -> int:
    return run_setup(
        Settings(),
        obs_config_dir=obs_config_dir,
        find_installation_problem=lambda: None,
        is_obs_running=is_obs_running,
        script_home=tmp_path / "data",
        choose_encoder=choose_encoder,
    )


def test_setup_waits_for_obs_to_have_been_opened_once(tmp_path: Path, capsys) -> None:
    # A never-opened OBS starts its setup wizard, whose Apply rewrites the current profile. If duotape's hidden OBS
    # were that first start, the profile would be Meeting, in the middle of a meeting.
    obs_config_dir = tmp_path / "never-opened"
    assert run_setup_with(obs_config_dir, tmp_path) == 1
    assert "open OBS once" in capsys.readouterr().out
    assert not (obs_config_dir / "basic/profiles/Meeting").exists()


@pytest.mark.parametrize(
    ("file_name", "general_section"),
    [
        ("user.ini", "[General]\nFirstRun=true\n"),  # OBS 31 and later
        ("user.ini", "\ufeff[General]\nFirstRun=true\n"),  # with a byte-order mark, which OBS also reads
        ("global.ini", "[General]\nFirstRun=true\n"),  # OBS 30
        ("global.ini", "[General]\nLastVersion=536936448\n"),  # OBS skips the wizard once a version is recorded
    ],
)
def test_a_first_start_recorded_by_obs_lets_setup_proceed(tmp_path: Path, file_name: str, general_section: str) -> None:
    obs_config_dir = tmp_path / "obs-studio"
    obs_config_dir.mkdir()
    (obs_config_dir / file_name).write_text(general_section, encoding="utf-8")
    assert run_setup_with(obs_config_dir, tmp_path) == 0


def test_a_first_run_flag_that_is_false_is_no_first_start(tmp_path: Path) -> None:
    obs_config_dir = tmp_path / "obs-studio"
    obs_config_dir.mkdir()
    (obs_config_dir / "user.ini").write_text("[Basic]\nFirstRun=true\n[General]\nFirstRun=false\n", encoding="utf-8")
    assert run_setup_with(obs_config_dir, tmp_path) == 1


def test_obs_opened_during_the_encoder_test_stops_setup(obs_config_dir: Path, tmp_path: Path) -> None:
    # The test encode takes up to seconds per GPU; an OBS opened meanwhile would overwrite the profile on exit.
    obs_state = {"is_open": False}

    def choose_encoder_while_obs_opens() -> EncoderChoice:
        obs_state["is_open"] = True
        return SOFTWARE_CHOICE

    exit_code = run_setup_with(
        obs_config_dir,
        tmp_path,
        is_obs_running=lambda: obs_state["is_open"],
        choose_encoder=choose_encoder_while_obs_opens,
    )
    assert exit_code == 1
    assert not (obs_config_dir / "basic/profiles/Meeting").exists()


def test_the_profiles_recordings_folder_is_read_back(obs_config_dir: Path, tmp_path: Path) -> None:
    settings = Settings(recordings_dir=tmp_path / "recordings")
    write_meeting_profile(obs_config_dir, settings, GPU_CHOICE)
    assert read_profile_recordings_dir(obs_config_dir, settings) == tmp_path / "recordings"


def test_no_profile_has_no_recordings_folder(obs_config_dir: Path) -> None:
    assert read_profile_recordings_dir(obs_config_dir, Settings()) is None


def test_a_profile_that_is_not_text_has_no_recordings_folder(obs_config_dir: Path) -> None:
    # doctor reads the profile; a damaged file must not end the whole report with a traceback.
    settings = Settings()
    target_dir = profile_dir(obs_config_dir, settings)
    target_dir.mkdir(parents=True, exist_ok=True)
    (target_dir / "basic.ini").write_bytes(b"[AdvOut]\nRecFilePath=/home/user/\xff\xfe\n")
    assert read_profile_recordings_dir(obs_config_dir, settings) is None
    assert read_profile_encoder(obs_config_dir, settings) is None


def write_profile_saving_to(obs_config_dir: Path, obs_recordings_dir: Path) -> None:
    write_meeting_profile(obs_config_dir, Settings(recordings_dir=obs_recordings_dir), SOFTWARE_CHOICE)


def test_no_profile_has_no_recordings_folder_problem(obs_config_dir: Path) -> None:
    assert obs_recordings_dir_problem(obs_config_dir, Settings()) is None


def test_obs_saving_to_duotapes_folder_is_no_problem_before_that_folder_exists(
    obs_config_dir: Path, tmp_path: Path
) -> None:
    # The session creates duotape's recordings folder before it starts OBS.
    settings = Settings(recordings_dir=tmp_path / "not yet created")
    write_profile_saving_to(obs_config_dir, settings.recordings_dir)
    assert obs_recordings_dir_problem(obs_config_dir, settings) is None


def test_obs_saving_to_another_folder_that_exists_is_no_problem(obs_config_dir: Path, tmp_path: Path) -> None:
    other_folder = tmp_path / "Videos"
    other_folder.mkdir()
    write_profile_saving_to(obs_config_dir, other_folder)
    assert obs_recordings_dir_problem(obs_config_dir, Settings(recordings_dir=tmp_path / "recordings")) is None


def test_obs_saving_to_a_missing_folder_is_named(obs_config_dir: Path, tmp_path: Path) -> None:
    missing_folder = tmp_path / "unplugged drive" / "Videos"
    write_profile_saving_to(obs_config_dir, missing_folder)
    problem = obs_recordings_dir_problem(obs_config_dir, Settings(recordings_dir=tmp_path / "recordings"))
    assert (
        problem == f"OBS saves its recordings to {missing_folder}, which does not exist — run 'duotape setup-obs' again"
    )


def test_obs_saving_to_a_file_is_named(obs_config_dir: Path, tmp_path: Path) -> None:
    not_a_folder = tmp_path / "Videos"
    not_a_folder.write_text("", encoding="utf-8")
    write_profile_saving_to(obs_config_dir, not_a_folder)
    problem = obs_recordings_dir_problem(obs_config_dir, Settings(recordings_dir=tmp_path / "recordings"))
    assert (
        problem == f"OBS saves its recordings to {not_a_folder}, which is not a folder — run 'duotape setup-obs' again"
    )


def fail_if_called() -> EncoderChoice:
    raise AssertionError("setup went on to test the encoders although OBS cannot be used")


@pytest.mark.parametrize(
    "problem",
    ["OBS Studio is not installed", "OBS Studio is a Flatpak", "OBS Studio 30.1 is older than 30.2"],
)
def test_setup_refuses_when_obs_cannot_be_used(tmp_path: Path, capsys, problem: str) -> None:
    # The never-opened folder would also be refused, with "open OBS once": the installation is checked first.
    obs_config_dir = tmp_path / "never-opened"
    exit_code = run_setup(
        Settings(),
        obs_config_dir=obs_config_dir,
        find_installation_problem=lambda: problem,
        choose_encoder=fail_if_called,
        is_obs_running=lambda: False,
        script_home=tmp_path / "data",
    )
    output = capsys.readouterr().out
    assert exit_code == 1
    assert f"error: {problem}" in output
    assert "open OBS once" not in output
    assert not obs_config_dir.exists()
    assert not (tmp_path / "data").exists()


def test_a_successful_setup_says_how_to_turn_video_on(obs_config_dir: Path, tmp_path: Path, capsys) -> None:
    config_path = tmp_path / "config.toml"
    exit_code = run_setup(
        Settings(),
        obs_config_dir=obs_config_dir,
        find_installation_problem=lambda: None,
        is_obs_running=lambda: False,
        script_home=tmp_path / "data",
        choose_encoder=lambda: SOFTWARE_CHOICE,
        config_path=config_path,
    )
    output_lines = capsys.readouterr().out.splitlines()
    assert exit_code == 0
    assert output_lines[-1] == video_default_hint(Settings(), config_path)
    assert f'set mode = "video" under [recording] in {config_path}' in output_lines[-1]
    assert output_lines[-2].startswith("Video encoder:")


def test_no_video_hint_when_video_is_already_the_default(obs_config_dir: Path, tmp_path: Path, capsys) -> None:
    exit_code = run_setup(
        Settings(default_mode="video"),
        obs_config_dir=obs_config_dir,
        find_installation_problem=lambda: None,
        is_obs_running=lambda: False,
        script_home=tmp_path / "data",
        choose_encoder=lambda: SOFTWARE_CHOICE,
        config_path=tmp_path / "config.toml",
    )
    assert exit_code == 0
    assert 'mode = "video"' not in capsys.readouterr().out


def test_the_video_hint_names_the_config_file_and_the_one_off_flag() -> None:
    hint = video_default_hint(Settings(), Path("/cfg/config.toml"))
    assert hint == (
        'To record video every time, set mode = "video" under [recording] in /cfg/config.toml. '
        "For one recording: duotape start --video"
    )
    assert video_default_hint(Settings(default_mode="video"), Path("/cfg/config.toml")) is None
