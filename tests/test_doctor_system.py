"""The checks of the system duotape runs on: tool versions, notifications, OBS's recordings folder, colour."""

from __future__ import annotations

import io
from pathlib import Path

import pytest

from conftest import run_as_another_user
from duotape.config import Settings
from duotape.doctor import run_doctor
from duotape.doctor_report import CheckLevel, DoctorCheck, format_check_line, format_summary_line, should_use_colour
from duotape.doctor_system import (
    check_ffmpeg,
    check_notifications,
    check_obs_recordings_dir,
    check_pygobject,
    check_recordings_dir_privacy,
    check_systemd,
    check_whisper_vad,
)

ANSI_ESCAPE = "\033["
RECORDINGS_DIR = Path("/home/user/Documents/Recordings")


def test_a_systemd_older_than_254_fails() -> None:
    # Every unit is started with systemd-run --expand-environment=no, which systemd 252 rejects.
    check = check_systemd(252)
    assert check.level is CheckLevel.FAIL
    assert "254" in check.message and "252" in check.message


def test_a_current_systemd_is_ok() -> None:
    assert check_systemd(259).level is CheckLevel.OK


def test_an_unreadable_systemd_version_warns() -> None:
    assert check_systemd(None).level is CheckLevel.WARN


@pytest.mark.parametrize("installed_version", [(5, 1), (4, 4)])
def test_an_ffmpeg_without_the_fd_protocol_fails(installed_version: tuple[int, int]) -> None:
    # The recorder writes through an inherited descriptor, which ffmpeg's fd: protocol, new in 6.0, reads.
    check = check_ffmpeg(installed_version)
    assert check.level is CheckLevel.FAIL
    assert "6.0 or later" in check.message


def test_an_ffmpeg_older_than_7_warns_that_it_is_untested() -> None:
    # No feature duotape uses is known to be missing from 6.x, so the warning claims no mechanism.
    check = check_ffmpeg((6, 1))
    assert check.level is CheckLevel.WARN
    assert "6.1" in check.message and "7.0 or later" in check.message and "untested" in check.message


def test_a_current_ffmpeg_is_ok() -> None:
    assert check_ffmpeg((8, 0)).level is CheckLevel.OK


def test_an_unreadable_ffmpeg_version_warns() -> None:
    assert check_ffmpeg(None).level is CheckLevel.WARN


def test_a_whisper_without_vad_warns() -> None:
    (check,) = check_whisper_vad(False, Path("/opt/whisper/whisper-cli"), is_transcription_off=False)
    assert check.level is CheckLevel.WARN
    assert "--vad" in check.message and "1.7.6" in check.message


def test_a_whisper_without_vad_is_ok_with_the_reason_when_transcription_is_off() -> None:
    (check,) = check_whisper_vad(False, Path("/opt/whisper/whisper-cli"), is_transcription_off=True)
    assert check.level is CheckLevel.OK
    assert check.message.startswith("transcriber: off ([transcription] enabled = false); to transcribe: ")
    assert "--vad" in check.message and "1.7.6" in check.message


@pytest.mark.parametrize("supports_vad", [True, None])
@pytest.mark.parametrize("is_transcription_off", [False, True])
def test_a_whisper_with_vad_or_one_that_cannot_be_asked_adds_no_line(
    supports_vad: bool | None, is_transcription_off: bool
) -> None:
    whisper_cli = Path("/opt/whisper/whisper-cli")
    assert check_whisper_vad(supports_vad, whisper_cli, is_transcription_off=is_transcription_off) == []


def test_libnotify_gives_notifications_with_buttons() -> None:
    check = check_notifications(has_libnotify=True, has_notify_send=False, has_notification_server=True, has_tray=True)
    assert check.level is CheckLevel.OK


def test_notify_send_alone_warns_about_buttons() -> None:
    check = check_notifications(has_libnotify=False, has_notify_send=True, has_notification_server=True, has_tray=True)
    assert check.level is CheckLevel.WARN
    assert "gir1.2-notify-0.7" in check.message


def test_no_notifications_with_a_tray_warns() -> None:
    check = check_notifications(has_libnotify=False, has_notify_send=False, has_notification_server=True, has_tray=True)
    assert check.level is CheckLevel.WARN


def test_no_notifications_and_no_tray_fails() -> None:
    # Then nothing would show that the room is being recorded.
    check = check_notifications(
        has_libnotify=False, has_notify_send=False, has_notification_server=True, has_tray=False
    )
    assert check.level is CheckLevel.FAIL


def test_no_notification_server_with_a_tray_warns() -> None:
    # libnotify and notify-send both need a server on the bus; sway or i3 without mako or dunst has none.
    check = check_notifications(has_libnotify=True, has_notify_send=True, has_notification_server=False, has_tray=True)
    assert check.level is CheckLevel.WARN
    assert "org.freedesktop.Notifications" in check.message


def test_no_notification_server_and_no_tray_fails() -> None:
    check = check_notifications(has_libnotify=True, has_notify_send=True, has_notification_server=False, has_tray=False)
    assert check.level is CheckLevel.FAIL


def test_obs_saving_video_elsewhere_warns(tmp_path: Path) -> None:
    (check,) = check_obs_recordings_dir(tmp_path, RECORDINGS_DIR)
    assert check.level is CheckLevel.WARN
    assert "setup-obs" in check.message and str(tmp_path) in check.message


def test_obs_saving_to_a_missing_folder_is_left_to_the_video_line(tmp_path: Path) -> None:
    # The video line already says the folder does not exist; this one would repeat it as a smaller problem.
    assert check_obs_recordings_dir(tmp_path / "unplugged drive", RECORDINGS_DIR) == []


@pytest.mark.parametrize("obs_recordings_dir", [RECORDINGS_DIR, None])
def test_obs_saving_to_the_recordings_folder_or_no_profile_adds_no_line(obs_recordings_dir: Path | None) -> None:
    assert check_obs_recordings_dir(obs_recordings_dir, RECORDINGS_DIR) == []


def test_a_report_line_without_colour_has_no_escape_codes() -> None:
    line = format_check_line(DoctorCheck(CheckLevel.WARN, "ffmpeg 6.1"), use_colour=False)
    assert ANSI_ESCAPE not in line
    assert "WARN" in line and "ffmpeg 6.1" in line


def test_a_report_line_with_colour_is_coloured() -> None:
    assert ANSI_ESCAPE in format_check_line(DoctorCheck(CheckLevel.OK, "systemd 259"), use_colour=True)


class TerminalStream(io.StringIO):
    def isatty(self) -> bool:
        return True


def test_colour_only_on_a_terminal_and_never_with_no_color() -> None:
    # The report used to carry escape codes into pipes, files and bug reports.
    assert should_use_colour(TerminalStream(), environment={}) is True
    assert should_use_colour(io.StringIO(), environment={}) is False
    assert should_use_colour(TerminalStream(), environment={"NO_COLOR": "1"}) is False
    # An empty NO_COLOR does not count (no-color.org).
    assert should_use_colour(TerminalStream(), environment={"NO_COLOR": ""}) is True


def test_the_report_printed_to_a_pipe_has_no_colour() -> None:
    printed = io.StringIO()
    checks = [DoctorCheck(CheckLevel.OK, "systemd 259"), DoctorCheck(CheckLevel.FAIL, "missing tools: ffmpeg")]
    exit_code = run_doctor(Settings(), collect_checks=lambda _settings: checks, stream=printed, environment={})
    assert exit_code == 1
    assert ANSI_ESCAPE not in printed.getvalue()
    assert "FAIL missing tools: ffmpeg" in printed.getvalue()


def test_a_recordings_folder_others_can_read_warns(tmp_path: Path) -> None:
    recordings_dir = tmp_path / "Recordings"
    recordings_dir.mkdir()
    recordings_dir.chmod(0o755)
    (check,) = check_recordings_dir_privacy(recordings_dir)
    assert check.level is CheckLevel.WARN
    assert "FAT" in check.message


def test_a_private_or_missing_recordings_folder_adds_no_line(tmp_path: Path) -> None:
    private_dir = tmp_path / "Recordings"
    private_dir.mkdir()
    private_dir.chmod(0o700)
    assert check_recordings_dir_privacy(private_dir) == []
    assert check_recordings_dir_privacy(tmp_path / "absent") == []


def test_a_recordings_folder_that_cannot_exist_fails(tmp_path: Path) -> None:
    # The configured folder sits under a regular file; doctor used to stop with a traceback.
    regular_file = tmp_path / "notes.txt"
    regular_file.write_text("", encoding="utf-8")
    (check,) = check_recordings_dir_privacy(regular_file / "Recordings")
    assert check.level is CheckLevel.FAIL
    assert "Recordings" in check.message


def test_a_recordings_folder_owned_by_someone_else_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recordings_dir = tmp_path / "Recordings"
    recordings_dir.mkdir()
    recordings_dir.chmod(0o700)
    run_as_another_user(monkeypatch)
    (check,) = check_recordings_dir_privacy(recordings_dir)
    assert check.level is CheckLevel.FAIL
    assert "another user" in check.message


def test_pygobject_present_is_ok() -> None:
    assert check_pygobject(True, "/usr/bin/python3") == DoctorCheck(CheckLevel.OK, "PyGObject (gi)")


def test_pygobject_missing_fails_naming_the_interpreter_and_the_packages() -> None:
    check = check_pygobject(False, "/home/user/.local/pipx/venvs/duotape/bin/python")
    assert check.level is CheckLevel.FAIL
    assert "/home/user/.local/pipx/venvs/duotape/bin/python cannot import gi" in check.message
    assert "python3-gi (Debian, Ubuntu), python3-gobject (Fedora) or python-gobject (Arch)" in check.message
    assert check.message.endswith(
        "if you installed duotape with pipx, reinstall it on the system's Python: "
        "pipx install --force --system-site-packages --python /usr/bin/python3 duotape"
    )


def test_the_summary_counts_each_level() -> None:
    checks = [
        DoctorCheck(CheckLevel.OK, "a"),
        DoctorCheck(CheckLevel.OK, "b"),
        DoctorCheck(CheckLevel.WARN, "c"),
        DoctorCheck(CheckLevel.FAIL, "d"),
    ]
    assert format_summary_line(checks) == "Summary: 2 ok, 1 warning, 1 failed"


def test_the_summary_says_warnings_for_any_count_but_one() -> None:
    assert format_summary_line([DoctorCheck(CheckLevel.OK, "a")]) == "Summary: 1 ok, 0 warnings, 0 failed"
    two_warnings = [DoctorCheck(CheckLevel.WARN, "a"), DoctorCheck(CheckLevel.WARN, "b")]
    assert format_summary_line(two_warnings) == "Summary: 0 ok, 2 warnings, 0 failed"


def test_run_doctor_ends_with_the_summary_counting_the_config_line() -> None:
    printed = io.StringIO()
    checks = [DoctorCheck(CheckLevel.OK, "systemd 259"), DoctorCheck(CheckLevel.WARN, "tray: none")]
    run_doctor(
        Settings(),
        config_problem="c.toml: unknown config key audio.mic",
        collect_checks=lambda _settings: checks,
        stream=printed,
        environment={},
    )
    assert printed.getvalue().splitlines()[-1] == "Summary: 1 ok, 1 warning, 1 failed"
