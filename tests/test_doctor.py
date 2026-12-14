from __future__ import annotations

import copy
import io
from dataclasses import replace
from pathlib import Path

import pytest

from duotape.audio_recorder import PULSE_CLIENT_NAME
from duotape.config import Settings, TranscriberSettings
from duotape.doctor import CheckLevel, DoctorCheck, collect_checks, run_doctor
from duotape.doctor_report import format_summary_line
from duotape.doctor_system import SystemReaders
from duotape.doctor_tray import LauncherEntry
from duotape.obs_encoder import VAAPI_ENCODER, EncoderChoice
from duotape.pipewire_graph import PipeWireGraph, parse_pw_dump

LAPTOP_SPEAKER = "alsa_output.pci-0000_00_1f.3-platform-sof_sdw.HiFi__Speaker__sink"
GPU_ENCODER = EncoderChoice(VAAPI_ENCODER, Path("/dev/dri/renderD128"))
CURRENT_WIREPLUMBER = (0, 5, 13)
OLD_WIREPLUMBER = (0, 5, 12)
VIDEO_SETTINGS = Settings(default_mode="video")
VIDEO_IS_OFF = 'off (mode = "audio"); to record video: '
TRANSCRIPTION_SETTINGS_OFF = Settings(transcribe_after_stop=False)
TRANSCRIPTION_IS_OFF = "transcriber: off ([transcription] enabled = false); to transcribe: "
OBS_NOT_INSTALLED = "obs is not installed"


def run_checks(
    settings: Settings,
    graph: PipeWireGraph,
    *,
    tools_present: bool = True,
    tray: bool = True,
    wireplumber_version: tuple[int, int, int] | None = CURRENT_WIREPLUMBER,
    autoswitch: bool | None = True,
    obs_version: tuple[int, int, int] | None = (32, 1, 0),
    video_encoder: EncoderChoice | None = GPU_ENCODER,
    screencast_portal_version: int | None = 5,
    systemd_version: int | None = 259,
    has_libnotify: bool = True,
    has_notify_send: bool = True,
    obs_recordings_dir: Path | None = None,
    ffmpeg_version: tuple[int, int] | None = (8, 0),
    supports_vad: bool | None = True,
    notification_server: bool = True,
    has_pygobject: bool = True,
    video_reason: str | None = None,
    free_gb: int = 100,
    tray_unit_state: str = "active",
    launcher_entry: LauncherEntry | None = None,
):
    def which(tool: str) -> str | None:
        is_present = has_notify_send if tool == "notify-send" else tools_present
        return f"/usr/bin/{tool}" if is_present else None

    return collect_checks(
        settings,
        which=which,
        free_space_gb=lambda _path: free_gb,
        read_graph=lambda: graph,
        video_reason=lambda: video_reason,
        read_obs_version=lambda: obs_version,
        read_video_encoder=lambda: video_encoder,
        read_screencast_portal_version=lambda: screencast_portal_version,
        system=SystemReaders(
            read_systemd_version=lambda: systemd_version,
            read_ffmpeg_version=lambda: ffmpeg_version,
            whisper_supports_vad=lambda _transcriber: supports_vad,
            is_libnotify_available=lambda: has_libnotify,
        ),
        read_obs_recordings_dir=lambda: obs_recordings_dir,
        has_pygobject=lambda: has_pygobject,
        tray_host_present=lambda: tray,
        notification_server_present=lambda: notification_server,
        read_wireplumber_version=lambda: wireplumber_version,
        read_autoswitch_setting=lambda: autoswitch,
        read_tray_state=lambda: tray_unit_state,
        read_launcher_entry=lambda: launcher_entry,
    )


@pytest.fixture(autouse=True)
def keep_doctor_off_the_real_machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail a test that asks the real systemd; the launcher entry is searched in empty folders."""

    def refuse_real_systemctl(arguments):
        raise AssertionError(f"a test asked the real systemd: {arguments}")

    monkeypatch.setattr("duotape.systemd_units._run_systemctl", refuse_real_systemctl)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "no-data-home"))
    monkeypatch.setenv("XDG_DATA_DIRS", str(tmp_path / "no-data-dirs"))


def wireplumber_warnings(checks) -> list[str]:
    return [check.message for check in checks if check.level is CheckLevel.WARN and "WirePlumber" in check.message]


def make_transcriber(home: Path) -> TranscriberSettings:
    """Create whisper-cli, the VAD model and the multilingual model under ``home``; return their settings."""
    for relative_path in ("bin/whisper-cli", "models/ggml-silero-v5.1.2.bin", "models/ggml-large-v3-turbo.bin"):
        (home / relative_path).parent.mkdir(parents=True, exist_ok=True)
        (home / relative_path).write_text("x")
    return TranscriberSettings.under(home)


def test_every_check_passes_with_a_transcriber_and_a_headset(tmp_path: Path, bluetooth_graph: PipeWireGraph) -> None:
    settings = Settings(transcriber=make_transcriber(tmp_path / "whisper"))
    checks = run_checks(settings, bluetooth_graph)
    assert all(check.level is CheckLevel.OK for check in checks), [c for c in checks if c.level is not CheckLevel.OK]


def test_a_language_without_its_own_model_names_the_multilingual_model(
    tmp_path: Path, bluetooth_graph: PipeWireGraph
) -> None:
    settings = Settings(language="fr", transcriber=make_transcriber(tmp_path / "whisper"))
    transcriber_checks = [check for check in run_checks(settings, bluetooth_graph) if "transcriber" in check.message]
    assert [check.level for check in transcriber_checks] == [CheckLevel.OK]
    assert "'fr' uses ggml-large-v3-turbo.bin (multilingual default)" in transcriber_checks[0].message


def test_a_missing_per_language_model_warns(tmp_path: Path, bluetooth_graph: PipeWireGraph) -> None:
    transcriber = make_transcriber(tmp_path / "whisper")
    missing_model = tmp_path / "whisper" / "models" / "fine-tuned-he.bin"
    settings = Settings(transcriber=replace(transcriber, models={"he": missing_model}))
    warnings = [check.message for check in run_checks(settings, bluetooth_graph) if check.level is CheckLevel.WARN]
    assert any("fine-tuned-he.bin" in message for message in warnings), warnings


def test_doctor_does_not_promise_to_switch_a_headset(bluetooth_music_mode_graph: PipeWireGraph) -> None:
    messages = [check.message for check in run_checks(Settings(), bluetooth_music_mode_graph)]
    assert not any("pinned" in message for message in messages), messages
    # Call mode is mentioned only as what WirePlumber does.
    assert all(message.startswith("WirePlumber") for message in messages if "call mode" in message), messages


def test_a_headset_microphone_on_an_old_wireplumber_warns(bluetooth_music_mode_graph: PipeWireGraph) -> None:
    warnings = wireplumber_warnings(
        run_checks(Settings(), bluetooth_music_mode_graph, wireplumber_version=OLD_WIREPLUMBER)
    )
    assert len(warnings) == 1
    assert "0.5.12" in warnings[0] and "0.5.13" in warnings[0]


def test_a_headset_microphone_on_a_current_wireplumber_is_fine(bluetooth_music_mode_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), bluetooth_music_mode_graph)
    assert wireplumber_warnings(checks) == []
    assert any(check.level is CheckLevel.OK and "WirePlumber 0.5.13" in check.message for check in checks)


def test_an_old_wireplumber_does_not_matter_for_a_laptop_microphone(headset_for_listening_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), headset_for_listening_graph, wireplumber_version=OLD_WIREPLUMBER, autoswitch=False)
    assert wireplumber_warnings(checks) == []


def test_a_headset_microphone_with_autoswitch_off_warns(bluetooth_music_mode_graph: PipeWireGraph) -> None:
    warnings = wireplumber_warnings(run_checks(Settings(), bluetooth_music_mode_graph, autoswitch=False))
    assert len(warnings) == 1
    assert "bluetooth.autoswitch-to-headset-profile" in warnings[0]


def test_an_old_wireplumber_does_not_matter_when_the_speaker_is_not_the_headset(
    bluetooth_music_mode_graph: PipeWireGraph,
) -> None:
    settings = Settings(speaker=LAPTOP_SPEAKER)
    checks = run_checks(settings, bluetooth_music_mode_graph, wireplumber_version=OLD_WIREPLUMBER)
    assert wireplumber_warnings(checks) == []


def test_wireplumber_0_4_is_not_asked_for_a_setting_it_does_not_have(bluetooth_graph: PipeWireGraph) -> None:
    # `wpctl settings` came with 0.5. WirePlumber 0.4 shows a headset's microphone only in call mode, as here.
    warnings = wireplumber_warnings(
        run_checks(Settings(), bluetooth_graph, wireplumber_version=(0, 4, 17), autoswitch=None)
    )
    assert len(warnings) == 1
    assert "0.4.17" in warnings[0]


def test_the_autoswitch_is_not_claimed_when_it_was_not_read(bluetooth_graph: PipeWireGraph) -> None:
    settings = Settings(speaker=LAPTOP_SPEAKER)
    checks = run_checks(settings, bluetooth_graph, wireplumber_version=(0, 4, 17), autoswitch=None)
    wireplumber_lines = [check.message for check in checks if check.message.startswith("WirePlumber")]
    assert wireplumber_lines == ["WirePlumber 0.4.17"]


def test_a_headset_microphone_with_an_unreadable_wireplumber_warns(bluetooth_music_mode_graph: PipeWireGraph) -> None:
    warnings = wireplumber_warnings(
        run_checks(Settings(), bluetooth_music_mode_graph, wireplumber_version=None, autoswitch=None)
    )
    assert any("version" in warning for warning in warnings)
    assert any("autoswitch" in warning for warning in warnings)


def test_missing_tools_are_a_failure_that_names_ffmpeg(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, tools_present=False)
    assert any(check.level is CheckLevel.FAIL and "ffmpeg" in check.message for check in checks)


def capturing_apps_line(checks) -> str:
    return next(check.message for check in checks if "capturing a microphone" in check.message)


def test_the_apps_that_count_as_a_call_are_named(bluetooth_graph: PipeWireGraph) -> None:
    # An app that always captures (a voice typer, EasyEffects) counts as a call that never ends.
    line = capturing_apps_line(run_checks(Settings(), bluetooth_graph))
    assert "Chrome, OBS" in line
    assert "[guard] ignored_capture_apps" in line


def test_an_ignored_app_is_not_named(laptop_graph: PipeWireGraph) -> None:
    line = capturing_apps_line(run_checks(Settings(ignored_capture_apps=("obs",)), laptop_graph))
    assert "OBS" not in line and line.startswith("no other app")


def test_duotapes_own_recorder_is_not_named(laptop_objects: list[dict]) -> None:
    # doctor may run while duotape records; its recorder's stream carries the name duotape gives it.
    objects = copy.deepcopy(laptop_objects)
    for item in objects:
        props = item.get("info", {}).get("props", {})
        if props.get("application.name") == "OBS":
            props["application.name"] = PULSE_CLIENT_NAME
    line = capturing_apps_line(run_checks(Settings(), parse_pw_dump(objects)))
    assert line.startswith("no other app")


def video_line(checks) -> tuple[CheckLevel, str]:
    return next((check.level, check.message) for check in checks if check.message.startswith("video:"))


def test_a_ready_obs_is_named_with_its_version(laptop_graph: PipeWireGraph) -> None:
    assert video_line(run_checks(Settings(), laptop_graph)) == (CheckLevel.OK, "video: OBS 32.1.0 ready")


def test_an_obs_whose_version_cannot_be_read_warns(laptop_graph: PipeWireGraph) -> None:
    level, message = video_line(run_checks(VIDEO_SETTINGS, laptop_graph, obs_version=None))
    assert level is CheckLevel.WARN
    assert "version" in message and "30.2" in message


def encoder_lines(checks) -> list[str]:
    return [check.message for check in checks if check.message.startswith("video encoder:")]


def test_the_profiles_encoder_is_named(laptop_graph: PipeWireGraph) -> None:
    assert encoder_lines(run_checks(Settings(), laptop_graph)) == [
        "video encoder: GPU H.264 (VAAPI on /dev/dri/renderD128), which passed a test encode"
    ]


def test_no_profile_names_no_encoder(laptop_graph: PipeWireGraph) -> None:
    assert encoder_lines(run_checks(Settings(), laptop_graph, video_encoder=None)) == []


def screen_capture_line(checks) -> tuple[CheckLevel, str]:
    return next((check.level, check.message) for check in checks if check.message.startswith("screen capture:"))


def test_a_screen_share_portal_that_answers_is_ok(laptop_graph: PipeWireGraph) -> None:
    level, message = screen_capture_line(run_checks(Settings(), laptop_graph))
    assert level is CheckLevel.OK and "portal" in message


def test_no_screen_share_portal_warns(laptop_graph: PipeWireGraph) -> None:
    # A bare X11 window manager has no ScreenCast portal, so OBS's screen source cannot start.
    level, message = screen_capture_line(run_checks(VIDEO_SETTINGS, laptop_graph, screencast_portal_version=None))
    assert level is CheckLevel.WARN
    assert "xdg-desktop-portal" in message


def test_missing_transcriber_and_tray_warn(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, tray=False)
    warnings = [check.message for check in checks if check.level is CheckLevel.WARN]
    assert any("transcriber" in message for message in warnings)
    assert any("tray" in message for message in warnings)


def test_loudspeakers_warn_about_echo(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph)
    assert any(check.level is CheckLevel.WARN and "speakers" in check.message for check in checks)


def test_a_launcher_language_needs_the_default_model_even_when_the_default_language_has_its_own(
    tmp_path: Path, bluetooth_graph: PipeWireGraph
) -> None:
    transcriber = make_transcriber(tmp_path / "whisper")
    transcriber.default_model.unlink()
    own_model = tmp_path / "whisper" / "models" / "fine-tuned-he.bin"
    own_model.write_text("x")
    settings = Settings(
        language="he", launcher_languages=("fr",), transcriber=replace(transcriber, models={"he": own_model})
    )
    warnings = [check.message for check in run_checks(settings, bluetooth_graph) if check.level is CheckLevel.WARN]
    assert any("ggml-large-v3-turbo.bin" in message for message in warnings), warnings


def test_doctor_fails_on_a_systemd_too_old_for_duotape(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, systemd_version=252)
    assert any(check.level is CheckLevel.FAIL and "systemd" in check.message for check in checks)


def test_doctor_fails_when_nothing_can_show_a_recording(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, tray=False, has_libnotify=False, has_notify_send=False)
    assert any(check.level is CheckLevel.FAIL and "notif" in check.message for check in checks)


def test_doctor_warns_when_obs_saves_video_elsewhere(laptop_graph: PipeWireGraph, tmp_path: Path) -> None:
    # A folder that exists: a missing one is reported on the video line instead.
    checks = run_checks(Settings(), laptop_graph, obs_recordings_dir=tmp_path)
    assert any(check.level is CheckLevel.WARN and str(tmp_path) in check.message for check in checks)


def test_doctor_warns_about_an_old_ffmpeg(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, ffmpeg_version=(6, 1))
    assert any(check.level is CheckLevel.WARN and check.message.startswith("ffmpeg 6.1") for check in checks)


def test_doctor_warns_about_a_whisper_without_vad(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, supports_vad=False)
    assert any(check.level is CheckLevel.WARN and "--vad" in check.message for check in checks)


def test_doctor_fails_with_no_notification_server_and_no_tray(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, tray=False, notification_server=False)
    assert any(check.level is CheckLevel.FAIL and "notif" in check.message for check in checks)


def test_a_missing_tool_gets_no_version_line(laptop_graph: PipeWireGraph) -> None:
    # "missing tools" already fails; a second line saying it "gave no version" would only confuse.
    checks = run_checks(Settings(), laptop_graph, tools_present=False)
    messages = [check.message for check in checks]
    assert not any(message.startswith(("systemd", "ffmpeg")) for message in messages)


def test_one_obs_stand_in_is_not_ignored(laptop_graph: PipeWireGraph, monkeypatch, tmp_path: Path) -> None:
    # A test that passed only the encoder's stand-in had it ignored, and read the real OBS folder.
    monkeypatch.setattr("duotape.obs_setup.default_obs_config_dir", lambda: tmp_path)
    checks = collect_checks(
        Settings(),
        which=lambda tool: f"/usr/bin/{tool}",
        free_space_gb=lambda _path: 100,
        read_graph=lambda: laptop_graph,
        video_reason=lambda: None,
        read_obs_version=lambda: (32, 1, 0),
        read_video_encoder=lambda: GPU_ENCODER,
        read_screencast_portal_version=lambda: 5,
        tray_host_present=lambda: True,
        notification_server_present=lambda: True,
        read_wireplumber_version=lambda: CURRENT_WIREPLUMBER,
        read_autoswitch_setting=lambda: True,
        system=SystemReaders(lambda: 259, lambda: (8, 0), lambda _transcriber: True, lambda: True),
        read_tray_state=lambda: "inactive",
        read_launcher_entry=lambda: None,
    )
    assert any(check.message.startswith("video encoder: GPU") for check in checks)


def test_doctor_warns_about_a_recordings_folder_others_can_read(laptop_graph: PipeWireGraph, tmp_path: Path) -> None:
    recordings_dir = tmp_path / "Recordings"
    recordings_dir.mkdir()
    recordings_dir.chmod(0o755)
    checks = run_checks(Settings(recordings_dir=recordings_dir), laptop_graph)
    assert any(check.level is CheckLevel.WARN and "private" in check.message for check in checks)


def test_without_pygobject_doctor_fails_first_and_names_the_fix(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, has_pygobject=False)
    assert checks[0].level is CheckLevel.FAIL
    assert "python3-gi" in checks[0].message and "--system-site-packages" in checks[0].message
    assert not any(c.message.startswith(("tray:", "notifications:", "screen capture:")) for c in checks)


def test_with_pygobject_the_first_line_says_so(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, has_pygobject=True)
    assert checks[0] == DoctorCheck(CheckLevel.OK, "PyGObject (gi)")


def test_doctor_reports_a_config_error_and_runs_the_rest() -> None:
    output = io.StringIO()
    exit_code = run_doctor(
        Settings(),
        config_problem="c.toml: unknown config key audio.mic",
        collect_checks=lambda _settings: [DoctorCheck(CheckLevel.OK, "tools: ffmpeg")],
        stream=output,
        environment={},
    )
    lines = output.getvalue().splitlines()
    assert exit_code == 1
    assert "FAIL" in lines[0]
    assert "config: c.toml: unknown config key audio.mic — the checks below use the defaults" in lines[0]
    assert "tools: ffmpeg" in lines[1]


def test_a_config_problem_ending_in_a_hint_reads_cleanly() -> None:
    # A did-you-mean hint ends in "?"; a "; " after it would read "?;".
    output = io.StringIO()
    run_doctor(
        Settings(),
        config_problem="c.toml: unknown config key audio.mircophone; did you mean audio.microphone?",
        collect_checks=lambda _settings: [],
        stream=output,
        environment={},
    )
    first_line = output.getvalue().splitlines()[0]
    expected_line = (
        "  FAIL config: c.toml: unknown config key audio.mircophone; did you mean audio.microphone? "
        "— the checks below use the defaults"
    )
    assert first_line == expected_line


def space_line(checks) -> tuple[CheckLevel, str]:
    return next((check.level, check.message) for check in checks if " GB free for " in check.message)


def test_with_video_off_a_missing_obs_is_ok_and_keeps_the_reason(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(Settings(), laptop_graph, video_reason=OBS_NOT_INSTALLED)
    assert video_line(checks) == (CheckLevel.OK, f"video: {VIDEO_IS_OFF}{OBS_NOT_INSTALLED}")


def test_with_video_on_a_missing_obs_still_warns(laptop_graph: PipeWireGraph) -> None:
    checks = run_checks(VIDEO_SETTINGS, laptop_graph, video_reason=OBS_NOT_INSTALLED)
    assert video_line(checks) == (CheckLevel.WARN, f"video: {OBS_NOT_INSTALLED}")


def test_with_video_off_an_unreadable_obs_version_is_ok_and_keeps_the_reason(laptop_graph: PipeWireGraph) -> None:
    level, message = video_line(run_checks(Settings(), laptop_graph, obs_version=None))
    assert level is CheckLevel.OK
    assert message.startswith(f"video: {VIDEO_IS_OFF}") and "30.2" in message


def test_with_video_off_no_screen_share_portal_is_ok_and_keeps_the_reason(laptop_graph: PipeWireGraph) -> None:
    level, message = screen_capture_line(run_checks(Settings(), laptop_graph, screencast_portal_version=None))
    assert level is CheckLevel.OK
    assert message.startswith(f"screen capture: {VIDEO_IS_OFF}") and "xdg-desktop-portal" in message


def test_with_video_off_space_for_audio_only_is_ok_and_keeps_the_reason(laptop_graph: PipeWireGraph) -> None:
    level, message = space_line(run_checks(Settings(), laptop_graph, free_gb=5))
    assert level is CheckLevel.OK
    assert VIDEO_IS_OFF in message and "20 GB" in message


def test_the_video_off_space_line_nests_no_parentheses(laptop_graph: PipeWireGraph) -> None:
    _level, message = space_line(run_checks(Settings(), laptop_graph, free_gb=5))
    open_parentheses = 0
    deepest_nesting = 0
    for character in message:
        if character == "(":
            open_parentheses += 1
            deepest_nesting = max(deepest_nesting, open_parentheses)
        elif character == ")":
            open_parentheses -= 1
    assert deepest_nesting <= 1, message


def test_with_video_on_space_for_audio_only_still_warns(laptop_graph: PipeWireGraph) -> None:
    level, message = space_line(run_checks(VIDEO_SETTINGS, laptop_graph, free_gb=5))
    assert level is CheckLevel.WARN
    assert "video needs 20 GB" in message


def test_with_video_off_too_little_space_for_audio_still_fails(laptop_graph: PipeWireGraph) -> None:
    assert space_line(run_checks(Settings(), laptop_graph, free_gb=1))[0] is CheckLevel.FAIL


def test_an_audio_report_whose_only_shortcoming_is_video_ends_with_no_warnings(
    tmp_path: Path, bluetooth_graph: PipeWireGraph
) -> None:
    settings = Settings(transcriber=make_transcriber(tmp_path / "whisper"))
    checks = run_checks(
        settings,
        bluetooth_graph,
        video_reason=OBS_NOT_INSTALLED,
        screencast_portal_version=None,
        free_gb=5,
    )
    assert format_summary_line(checks).endswith("0 warnings, 0 failed")


def transcriber_lines(checks) -> list[tuple[CheckLevel, str]]:
    return [(check.level, check.message) for check in checks if check.message.startswith("transcriber")]


def test_with_transcription_off_a_missing_transcriber_is_ok_and_keeps_the_reason(laptop_graph: PipeWireGraph) -> None:
    # `duotape transcribe <file>` still needs whisper.cpp, so the user must still learn what is missing.
    (line,) = transcriber_lines(run_checks(TRANSCRIPTION_SETTINGS_OFF, laptop_graph))
    level, message = line
    assert level is CheckLevel.OK
    assert message.startswith(f"{TRANSCRIPTION_IS_OFF}missing ")
    assert str(TRANSCRIPTION_SETTINGS_OFF.transcriber.whisper_cli) in message


def test_with_transcription_on_a_missing_transcriber_still_warns(laptop_graph: PipeWireGraph) -> None:
    (line,) = transcriber_lines(run_checks(Settings(), laptop_graph))
    level, message = line
    assert level is CheckLevel.WARN
    assert message.startswith("transcriber not ready: missing ")


def test_with_transcription_off_a_whisper_without_vad_is_ok_and_keeps_the_reason(
    tmp_path: Path, laptop_graph: PipeWireGraph
) -> None:
    settings = replace(TRANSCRIPTION_SETTINGS_OFF, transcriber=make_transcriber(tmp_path / "whisper"))
    vad_lines = [
        line for line in transcriber_lines(run_checks(settings, laptop_graph, supports_vad=False)) if "--vad" in line[1]
    ]
    assert len(vad_lines) == 1
    level, message = vad_lines[0]
    assert level is CheckLevel.OK
    assert message.startswith(TRANSCRIPTION_IS_OFF) and "1.7.6" in message


def test_with_transcription_on_a_whisper_without_vad_still_warns(tmp_path: Path, laptop_graph: PipeWireGraph) -> None:
    settings = Settings(transcriber=make_transcriber(tmp_path / "whisper"))
    vad_lines = [
        line for line in transcriber_lines(run_checks(settings, laptop_graph, supports_vad=False)) if "--vad" in line[1]
    ]
    assert [level for level, _message in vad_lines] == [CheckLevel.WARN]


def test_a_report_whose_only_shortcomings_are_features_turned_off_ends_with_no_warnings(
    bluetooth_graph: PipeWireGraph,
) -> None:
    checks = run_checks(
        TRANSCRIPTION_SETTINGS_OFF,
        bluetooth_graph,
        video_reason=OBS_NOT_INSTALLED,
        screencast_portal_version=None,
        free_gb=5,
        supports_vad=False,
    )
    assert format_summary_line(checks).endswith("0 warnings, 0 failed")


# the tray app and the launcher entry

TOGGLING_ENTRY_EXEC = "/home/me/.local/bin/duotape toggle"


def messages_starting_with(checks, prefix: str):
    return [check for check in checks if check.message.startswith(prefix)]


def test_doctor_says_whether_the_tray_app_runs(bluetooth_graph: PipeWireGraph) -> None:
    running = messages_starting_with(run_checks(Settings(), bluetooth_graph, tray_unit_state="active"), "tray app")
    stopped = messages_starting_with(run_checks(Settings(), bluetooth_graph, tray_unit_state="inactive"), "tray app")
    assert [(check.level, check.message) for check in running] == [(CheckLevel.OK, "tray app: running")]
    assert [(check.level, check.message) for check in stopped] == [
        (CheckLevel.OK, "tray app: not running; open duotape from the app grid to start it")
    ]


@pytest.mark.parametrize("state", ["inactive", "failed", "deactivating"])
def test_doctor_says_a_tray_app_that_is_not_running_is_not_running(bluetooth_graph: PipeWireGraph, state: str) -> None:
    checks = messages_starting_with(run_checks(Settings(), bluetooth_graph, tray_unit_state=state), "tray app")
    assert [check.message for check in checks] == ["tray app: not running; open duotape from the app grid to start it"]


def test_doctor_warns_about_a_launcher_entry_that_still_toggles(bluetooth_graph: PipeWireGraph) -> None:
    entry = LauncherEntry(Path("/home/me/.local/share/applications/duotape.desktop"), TOGGLING_ENTRY_EXEC)
    checks = messages_starting_with(run_checks(Settings(), bluetooth_graph, launcher_entry=entry), "launcher entry")
    assert [(check.level, check.message) for check in checks] == [
        (
            CheckLevel.WARN,
            f"launcher entry: {entry.path} still starts a recording on a click; run duotape install-desktop again",
        )
    ]


def test_doctor_tells_a_package_to_update_when_the_toggling_entry_is_under_usr(bluetooth_graph: PipeWireGraph) -> None:
    entry = LauncherEntry(Path("/usr/share/applications/duotape.desktop"), "/usr/bin/duotape toggle")
    checks = messages_starting_with(run_checks(Settings(), bluetooth_graph, launcher_entry=entry), "launcher entry")
    assert [(check.level, check.message) for check in checks] == [
        (
            CheckLevel.WARN,
            f"launcher entry: {entry.path} still starts a recording on a click; update the duotape package",
        )
    ]


def test_doctor_has_no_launcher_line_for_an_entry_that_opens_the_tray(bluetooth_graph: PipeWireGraph) -> None:
    entry = LauncherEntry(Path("/usr/share/applications/duotape.desktop"), "/usr/bin/duotape tray")
    checks = run_checks(Settings(), bluetooth_graph, launcher_entry=entry)
    assert messages_starting_with(checks, "launcher entry") == []


def test_doctor_has_no_launcher_line_without_an_entry(bluetooth_graph: PipeWireGraph) -> None:
    assert messages_starting_with(run_checks(Settings(), bluetooth_graph, launcher_entry=None), "launcher entry") == []


def test_doctor_reads_a_quoted_toggling_exec(bluetooth_graph: PipeWireGraph) -> None:
    entry = LauncherEntry(Path("/home/me/.local/share/applications/duotape.desktop"), '"/my tools/duotape" toggle')
    checks = messages_starting_with(run_checks(Settings(), bluetooth_graph, launcher_entry=entry), "launcher entry")
    assert [check.level for check in checks] == [CheckLevel.WARN]
