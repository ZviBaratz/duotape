from __future__ import annotations

import argparse
import contextlib
import dataclasses
import json
import logging
import os
import shlex
import signal
import stat
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any, NoReturn

import pytest

from duotape import listening_copy
from duotape.button_notice import ButtonNotice, NoticeButton
from duotape.cli import (
    ALREADY_RECORDING_MESSAGE,
    INTERRUPTED_MESSAGE,
    STOP_WAIT_INTERRUPTED_MESSAGE,
    TRANSCRIBE_USAGE,
    TRANSCRIPTION_INTERRUPTED_MESSAGE,
    _session_command,
    build_parser,
    log_level_for,
    main,
    notifies_on_error,
    run_and_exit,
)
from duotape.cli_dependencies import CliDependencies
from duotape.config import DEFAULT_CONFIG_TEMPLATE, VIDEO_MODE, ConfigError, Settings, load_settings
from duotape.desktop_entry import render_desktop_entry
from duotape.due_work import DueKind, DueMark, read_due_mark, write_due_mark
from duotape.launcher_location import LauncherNotFoundError
from duotape.listening_copy import ListeningCopyError
from duotape.listening_copy_job import ListeningCopyJob, launch_listening_copy_unit
from duotape.notifications import Urgency
from duotape.package_data import DESKTOP_ENTRY_TEMPLATE, ICON_APP, ICON_WARNING
from duotape.runtime_paths import RuntimePaths
from duotape.session_dependencies import SessionRequest
from duotape.session_request import take_session_title
from duotape.session_state import SessionPhase, SessionStatus, read_status, write_status
from duotape.session_wait import BUSY_MESSAGE, INTERRUPTED_EXIT_CODE, describe_saved_session
from duotape.systemd_units import SESSION_UNIT, TRAY_UNIT, ManagerStopState, UnitError, session_properties
from duotape.transcription_job import launch_transcription_unit
from duotape.transcription_phase import read_live_phases
from fake_desktop_tools import NO_GNOME_ENV_VAR, TrialDesktop, read_duotape_shortcut_key, set_custom_list
from fakes import FAKE_LAUNCHER as LAUNCHER
from fakes import make_cli_dependencies

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")

SOURCE_DIR = Path(__file__).resolve().parent.parent / "src"
SUBPROCESS_TIMEOUT_S = 30


# The wall clock `FakeSystem` reports, in seconds since the epoch.
FAKE_NOW_S = 1_800_000_000.0

# What a discard that left items behind reports, as its status's warnings.
DISCARD_ITEMS_LEFT = ["Could not delete /r/x/x.mka: Permission denied.", "Your other files in /r/x were kept."]


class FakeSystem:
    def __init__(self, paths: RuntimePaths, unit_state: str = "inactive") -> None:
        self.paths = paths
        self.state = unit_state
        self.started: list[tuple[str, list[str]]] = []
        self.stopped: list[tuple[str, bool]] = []
        self.notifications: list[str] = []
        self.notification_icons: list[str] = []
        self.obs_closes = 0
        self.now_s = FAKE_NOW_S
        self.served: list[tuple[ButtonNotice, list[NoticeButton]]] = []
        # The resident's unit is told apart from the session's: starting one must not make the other "active".
        self.tray_state = "inactive"
        self.launch_notices: list[str] = []
        # The transcription turn's "turn taken" and "turn let go", in order with what a test notes itself.
        self.job_events: list[str] = []
        # What the systemd managers say when a job's stop signal makes it ask: a logout or a power-off by default.
        self.manager_stop_state = ManagerStopState.STOPPING
        self.manager_stop_questions = 0

    def dependencies(self, settings: Settings | None = None) -> CliDependencies:
        return make_cli_dependencies(
            self.paths,
            load_settings=lambda: settings or Settings(),
            unit_state=lambda unit: self.tray_state if unit == TRAY_UNIT else self.state,
            start_unit=self.start_unit,
            stop_unit=self.stop_unit,
            notify=self.record_notification,
            wall_clock=lambda: self.now_s,
            environment={"WAYLAND_DISPLAY": "wayland-0"},
            close_leftover_obs=self.close_leftover_obs,
            serve_buttons=self.serve_buttons,
            notify_replacing=lambda _id_file, summary, _body: self.launch_notices.append(summary),
            read_manager_stop_state=self.read_manager_stop_state,
            hold_transcription_turn=self.hold_transcription_turn,
        )

    def read_manager_stop_state(self) -> ManagerStopState:
        self.manager_stop_questions += 1
        return self.manager_stop_state

    @contextlib.contextmanager
    def hold_transcription_turn(self, paths: RuntimePaths) -> Iterator[None]:
        """Note the turn as taken, with the phase the unit says it is in then, and as let go after the block."""
        self.job_events.append(f"turn taken ({live_phase_names(paths)})")
        try:
            yield
        finally:
            self.job_events.append("turn let go")

    def serve_buttons(self, notice: ButtonNotice, buttons: Sequence[NoticeButton]) -> bool:
        self.served.append((notice, list(buttons)))
        return True

    def record_notification(
        self, summary: str, body: str, *_urgency: object, icon: str = ICON_APP, **_options: object
    ) -> None:
        self.notifications.append(summary)
        self.notification_icons.append(icon)

    def close_leftover_obs(self) -> bool:
        self.obs_closes += 1
        return True

    def start_unit(self, unit: str, command: Sequence[str], **_options: object) -> None:
        self.started.append((unit, list(command)))
        if unit == TRAY_UNIT:
            self.tray_state = "active"
        else:
            self.state = "active"

    def stop_unit(self, unit: str, *, wait: bool) -> None:
        self.stopped.append((unit, wait))


def live_phase_names(paths: RuntimePaths) -> str:
    """Return the phases the transcription phase files say now, for an event log: "waiting", "making" or "none"."""
    phase_names = [str(progress.phase) for progress in read_live_phases(paths, lambda _pid: True)]
    return ", ".join(phase_names) or "none"


def test_toggle_starts_when_status_stale(paths: RuntimePaths) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", "2026-11-24T14:00", "/r/x"))
    system = FakeSystem(paths, unit_state="inactive")
    assert main(["toggle"], system.dependencies()) == 0
    unit, command = system.started[0]
    assert unit == SESSION_UNIT
    assert command[:2] == [str(LAUNCHER), "_session"]
    assert "--mode=audio" in command
    assert system.stopped == []


def test_toggle_stops_when_active(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["toggle"], system.dependencies()) == 0
    assert system.stopped == [(SESSION_UNIT, False)]
    assert system.started == []


def test_toggle_ignores_a_second_press_within_the_debounce_window(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="inactive")
    main(["toggle"], system.dependencies())
    system.now_s = FAKE_NOW_S + 1
    main(["toggle"], system.dependencies())
    assert system.stopped == []
    system.now_s = FAKE_NOW_S + 3
    main(["toggle"], system.dependencies())
    assert system.stopped == [(SESSION_UNIT, False)]


def test_toggle_busy_while_saving(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    main(["toggle"], system.dependencies())
    assert system.started == [] and system.stopped == []
    assert system.notifications and "saving" in system.notifications[0].lower()


def test_cli_parses_start_flags(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    main(
        ["start", "--audio-only", "--language", "he", "--title", "Board call", "--no-transcribe"], system.dependencies()
    )
    _unit, command = system.started[0]
    assert command[2:] == ["--mode=audio", "--language=he", "--no-transcribe"]
    assert take_session_title(paths) == "Board call"


@pytest.mark.parametrize("command_name", ["start", "transcribe"])
def test_a_language_that_is_not_a_language_code_is_refused_before_anything_runs(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], command_name: str
) -> None:
    system = FakeSystem(paths)
    recording_argument = ["/r/x.mka"] if command_name == "transcribe" else []
    with pytest.raises(SystemExit) as exit_info:
        main([command_name, *recording_argument, "--language", "en-US"], system.dependencies())
    assert exit_info.value.code == 2
    assert system.started == []
    assert "language code" in capsys.readouterr().err


def test_start_refuses_when_active(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["start"], system.dependencies()) == 1
    assert system.started == []


def test_stop_without_transcript_writes_request(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["stop", "--no-transcribe"], system.dependencies()) == 0
    assert json.loads(paths.stop_request_file.read_text())["transcribe"] is False
    assert system.stopped == [(SESSION_UNIT, False)]


def test_stop_when_idle_is_harmless(paths: RuntimePaths) -> None:
    system = FakeSystem(paths, unit_state="inactive")
    assert main(["stop"], system.dependencies()) == 0
    assert system.stopped == []


def test_print_default_config_prints_the_template(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--print-default-config"], FakeSystem(paths).dependencies()) == 0
    assert capsys.readouterr().out == DEFAULT_CONFIG_TEMPLATE


@pytest.fixture
def installed_launcher(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An executable ``duotape`` that the CLI finds as its launcher."""
    launcher_file = tmp_path / "venv" / "bin" / "duotape"
    launcher_file.parent.mkdir(parents=True)
    launcher_file.write_text("#!/bin/sh\n", encoding="utf-8")
    launcher_file.chmod(0o755)
    monkeypatch.setattr("duotape.cli.launcher_path", lambda: launcher_file)
    return launcher_file


def test_install_desktop_needs_no_login_session_and_sends_no_notification(
    trial_desktop: TrialDesktop, installed_launcher: Path, desktop_notifications: list[str]
) -> None:
    # The trial desktop has no XDG_RUNTIME_DIR: an install may run over ssh.
    assert main(["install-desktop"]) == 0
    assert f"Exec={installed_launcher} tray" in trial_desktop.desktop_entry.read_text(encoding="utf-8")
    assert desktop_notifications == []


def test_install_desktop_reports_an_invalid_config_on_stderr_only(
    trial_desktop: TrialDesktop,
    installed_launcher: Path,
    capsys: pytest.CaptureFixture[str],
    desktop_notifications: list[str],
) -> None:
    trial_desktop.config_file.parent.mkdir(parents=True)
    trial_desktop.config_file.write_text('[launcher]\nlanguages = ["en-US"]\n', encoding="utf-8")
    assert main(["install-desktop"]) == 1
    assert "launcher.languages" in capsys.readouterr().err
    assert not trial_desktop.desktop_entry.exists()
    assert desktop_notifications == []


def test_install_desktop_without_a_launcher_says_how_to_run_duotape(
    trial_desktop: TrialDesktop,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    desktop_notifications: list[str],
) -> None:
    def no_launcher() -> Path:
        raise LauncherNotFoundError("cannot find the duotape command")

    monkeypatch.setattr("duotape.cli.launcher_path", no_launcher)
    assert main(["install-desktop"]) == 1
    assert "cannot find the duotape command" in capsys.readouterr().err
    assert desktop_notifications == []


def test_uninstall_desktop_passes_its_options_on(
    trial_desktop: TrialDesktop, installed_launcher: Path, desktop_notifications: list[str]
) -> None:
    main(["install-desktop"])
    assert main(["uninstall-desktop", "--purge-config"]) == 0
    assert not trial_desktop.desktop_entry.exists()
    assert not trial_desktop.config_file.exists()
    assert desktop_notifications == []


def test_uninstall_desktop_exits_non_zero_when_something_was_kept(
    trial_desktop: TrialDesktop, desktop_notifications: list[str]
) -> None:
    trial_desktop.config_file.parent.mkdir(parents=True)
    trial_desktop.config_file.write_text("not toml [", encoding="utf-8")
    # The OBS profile's name is in the config, which cannot be read.
    assert main(["uninstall-desktop", "--remove-obs-profile"]) == 1


def test_gnome_shortcut_install_runs_the_helper_with_the_launcher(
    trial_desktop: TrialDesktop, installed_launcher: Path
) -> None:
    set_custom_list(trial_desktop.store, "@as []")
    assert main(["gnome-shortcut", "install", "--binding", "<Super><Alt>m"]) == 0
    assert read_duotape_shortcut_key(trial_desktop.store, "command") == f"{installed_launcher} toggle"
    assert read_duotape_shortcut_key(trial_desktop.store, "binding") == "<Super><Alt>m"


def test_gnome_shortcut_passes_the_helpers_exit_code_on(
    trial_desktop: TrialDesktop, installed_launcher: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(NO_GNOME_ENV_VAR, "1")
    assert main(["gnome-shortcut", "check"]) == 1


def test_the_hidden_desktop_entry_command_is_gone(paths: RuntimePaths) -> None:
    # install-desktop renders the entry itself now.
    with pytest.raises(SystemExit) as exit_info:
        main(["_desktop-entry", "--template", "x", "--launcher", "y"], FakeSystem(paths).dependencies())
    assert exit_info.value.code == 2


def test_transcribe_help_names_the_three_accepted_layouts(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["transcribe", "--help"], FakeSystem(paths).dependencies())
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "two mono streams" in help_text
    assert "OBS recording" in help_text
    assert "stereo file: left = the other side, right = you" in help_text


def help_text_of(arguments: list[str], paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> str:
    """Return the output of ``duotape`` run with ``arguments`` (a ``--help``), on one line of single spaces."""
    with pytest.raises(SystemExit) as exit_info:
        main(arguments, FakeSystem(paths).dependencies())
    assert exit_info.value.code == 0
    return " ".join(capsys.readouterr().out.split())


def test_transcribe_help_shows_the_recording_as_required(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    help_text = help_text_of(["transcribe", "--help"], paths, capsys)
    assert "[recording]" not in help_text
    assert "[RECORDING]" not in help_text
    assert "[--notify] RECORDING" in help_text
    assert "duotape's .mka, an OBS recording, or a stereo file" in help_text


def test_transcribe_usage_matches_what_argparse_builds_from_the_options() -> None:
    """``TRANSCRIBE_USAGE`` is written out by hand, so it must follow the parser's options (``usage:`` removed)."""
    root_parser = build_parser()
    subcommands_action = next(
        action for action in root_parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    transcribe_parser = subcommands_action.choices["transcribe"]
    transcribe_parser.usage = None  # argparse then builds the usage from the options, as without the override
    transcribe_parser.color = (
        False  # Python 3.14 colours the usage under FORCE_COLOR; escape codes would break the compare
    )
    generated_usage = " ".join(transcribe_parser.format_usage().removeprefix("usage:").split())
    # The only difference is meant: the recording is optional to the parser (the units pass --job) but required to you.
    expected_usage = " ".join(TRANSCRIBE_USAGE.split()).replace("RECORDING", "[RECORDING]")
    assert generated_usage == expected_usage


def test_uninstall_help_says_what_it_keeps(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    help_text = help_text_of(["uninstall-desktop", "--help"], paths, capsys)
    assert "the launcher entry, the icons, the OBS control script and the GNOME shortcut" in help_text
    assert "the config and OBS's profile only when asked; recordings never" in help_text


def test_top_level_help_points_to_doctor_and_the_readme(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    help_text = help_text_of(["--help"], paths, capsys)
    assert "First run 'duotape doctor'." in help_text
    assert "Documentation: https://github.com/ZviBaratz/duotape#readme" in help_text


def test_stop_while_saving_waits_with_wait(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    states = iter(["deactivating", "deactivating", "inactive"])
    dependencies = system.dependencies()
    dependencies.unit_state = lambda _unit: next(states, "inactive")
    assert main(["stop", "--wait"], dependencies) == 0
    assert system.stopped == []
    assert "saving" in capsys.readouterr().out.lower()
    assert next(states, "drained") == "drained"


def test_stop_while_saving_without_wait_says_so(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    assert main(["stop"], system.dependencies()) == 0
    assert "saving" in capsys.readouterr().out.lower()


def test_stop_wait_queues_the_stop_then_polls_until_saved(paths: RuntimePaths) -> None:
    # A video session's stop (OBS saves, then closes) can outlast systemctl's 15 s call timeout (2026-11-24).
    system = FakeSystem(paths, unit_state="active")
    states = iter(["active", "deactivating", "deactivating", "inactive"])
    dependencies = system.dependencies()
    dependencies.unit_state = lambda _unit: next(states, "inactive")
    assert main(["stop", "--wait"], dependencies) == 0
    assert system.stopped == [(SESSION_UNIT, False)]
    assert next(states, "drained") == "drained"


def raise_config_error() -> Settings:
    raise ConfigError("unknown config key audio.mircophone")


def test_doctor_with_a_bad_config_still_runs(
    paths: RuntimePaths, desktop_notifications: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    reported_problems: list[str | None] = []

    def record_config_problem(_settings: Settings, *, config_problem: str | None = None) -> int:
        reported_problems.append(config_problem)
        return 1

    monkeypatch.setattr("duotape.doctor.run_doctor", record_config_problem)
    system = FakeSystem(paths)
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(["doctor"], dependencies) == 1
    assert reported_problems == ["unknown config key audio.mircophone"]
    assert system.notifications == []
    assert desktop_notifications == []


@pytest.mark.parametrize(
    "config_bytes",
    [
        b'[recording]\nfolder = "~Documents/Recordings"\n',  # a home folder of no user: expanduser fails
        '[recording]\ntitle = "Besprechung für"\n'.encode("latin-1"),  # not UTF-8: the read fails
    ],
)
def test_doctor_reports_a_config_value_python_cannot_expand_or_decode(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, config_bytes: bytes
) -> None:
    config_path = tmp_path / "config.toml"
    config_path.write_bytes(config_bytes)
    reported_problems: list[str | None] = []

    def record_config_problem(_settings: Settings, *, config_problem: str | None = None) -> int:
        reported_problems.append(config_problem)
        return 1

    monkeypatch.setattr("duotape.doctor.run_doctor", record_config_problem)
    dependencies = FakeSystem(paths).dependencies()
    dependencies.load_settings = lambda: load_settings(config_path)
    assert main(["doctor"], dependencies) == 1
    (config_problem,) = reported_problems
    assert config_problem is not None and config_problem.startswith(f"{config_path}: ")


def test_toggle_stops_a_recording_when_the_config_is_invalid(
    paths: RuntimePaths, desktop_notifications: list[str]
) -> None:
    # A typo saved in the config file during a recording must not leave the key unable to stop it.
    system = FakeSystem(paths, unit_state="active")
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(["toggle"], dependencies) == 0
    assert system.stopped == [(SESSION_UNIT, False)]
    assert desktop_notifications == []


def test_toggle_reports_an_invalid_config_when_it_would_start(
    paths: RuntimePaths, desktop_notifications: list[str]
) -> None:
    system = FakeSystem(paths, unit_state="inactive")
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(["toggle"], dependencies) == 1
    assert system.started == []
    assert system.notifications == ["duotape could not do that"]
    assert desktop_notifications == []


def test_after_session_reports_a_crash_when_the_config_is_invalid(
    paths: RuntimePaths, desktop_notifications: list[str]
) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", "2026-11-24T14:00", "/r/x"))
    system = FakeSystem(paths, unit_state="inactive")
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(["_after-session"], dependencies) == 0
    assert system.notifications == ["Recording stopped unexpectedly"]
    assert system.obs_closes == 1
    assert desktop_notifications == []


def test_start_marks_the_session_starting_before_the_unit_exists(paths: RuntimePaths) -> None:
    # If the unit dies before its supervisor writes a status, this mark is all the after-session step has to go on.
    system = FakeSystem(paths)
    phases_seen_by_systemd: list[SessionPhase | None] = []

    def start_unit_noting_the_status(unit: str, command: Sequence[str], **options: object) -> None:
        status = read_status(paths.status_file)
        phases_seen_by_systemd.append(status.phase if status else None)
        system.start_unit(unit, command, **options)

    dependencies = system.dependencies()
    dependencies.start_unit = start_unit_noting_the_status
    assert main(["start", "--audio-only"], dependencies) == 0
    assert phases_seen_by_systemd == [SessionPhase.STARTING]
    status = read_status(paths.status_file)
    assert status is not None and status.mode == "audio" and status.folder == ""


def test_a_refused_unit_start_marks_the_session_failed(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)

    def refuse_to_start(unit: str, command: Sequence[str], **options: object) -> None:
        raise UnitError("could not start duotape-session: unit already loaded")

    dependencies = system.dependencies()
    dependencies.start_unit = refuse_to_start
    assert main(["toggle"], dependencies) == 1
    assert system.notifications == ["duotape could not do that"]
    status = read_status(paths.status_file)
    assert status is not None and status.phase is SessionPhase.FAILED


def test_the_title_reaches_the_session_in_a_private_file_not_its_arguments(paths: RuntimePaths) -> None:
    # Every local user can read a process's arguments, and the session's ran for the whole meeting.
    system = FakeSystem(paths)
    main(["start", "--title=-1 on 1 $HOME", "--audio-only"], system.dependencies())
    _unit, command = system.started[0]
    assert not any("on 1" in argument for argument in command)
    assert stat.S_IMODE(paths.session_request_file.stat().st_mode) == 0o600
    assert take_session_title(paths) == "-1 on 1 $HOME"
    assert not paths.session_request_file.exists()


def test_a_refused_session_unit_leaves_no_title_behind(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)

    def refuse_to_start(unit: str, command: Sequence[str], **options: object) -> None:
        raise UnitError("could not start duotape-session: unit already loaded")

    dependencies = system.dependencies()
    dependencies.start_unit = refuse_to_start
    main(["start", "--title", "Board call"], dependencies)
    assert not paths.session_request_file.exists()


def test_the_session_takes_a_missing_title_as_the_default(paths: RuntimePaths) -> None:
    assert take_session_title(paths) is None


def test_transcribe_needs_a_recording_or_a_job(paths: RuntimePaths) -> None:
    with pytest.raises(SystemExit):
        main(["transcribe"], FakeSystem(paths).dependencies())


def test_the_session_reads_its_title_from_the_private_file(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from duotape import session

    requests: list[SessionRequest] = []

    class SupervisorThatRecordsItsRequest:
        def __init__(self, request: SessionRequest, *_arguments: object) -> None:
            requests.append(request)

        def run(self) -> int:
            return 0

    monkeypatch.setattr(session, "SessionSupervisor", SupervisorThatRecordsItsRequest)
    monkeypatch.setattr(session, "production_dependencies", lambda *_arguments: None)
    system = FakeSystem(paths)
    main(["start", "--title", "Board call", "--audio-only"], system.dependencies())
    _unit, command = system.started[0]
    assert main(command[1:], system.dependencies()) == 0
    (request,) = requests
    assert request.title == "Board call" and request.mode == "audio"
    assert not paths.session_request_file.exists()


def test_a_title_that_cannot_be_written_is_reported_without_a_starting_mark(paths: RuntimePaths) -> None:
    # A STARTING mark with no unit behind it would never be replaced.
    paths.session_request_file.mkdir()
    (paths.session_request_file / "blocker").write_text("", encoding="utf-8")
    system = FakeSystem(paths)
    assert main(["start", "--title", "Board call"], system.dependencies()) == 1
    assert not system.started
    assert not paths.status_file.exists()


def no_launcher() -> Path:
    raise LauncherNotFoundError("cannot find the duotape command")


def test_commands_that_start_nothing_need_no_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop_notifications: list[str]
) -> None:
    # As `python -m duotape status` with no duotape command beside Python or on PATH.
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr("duotape.cli_dependencies.launcher_path", no_launcher)
    # Not this machine's systemd: a CI container has none, and the test is about the launcher.
    monkeypatch.setattr("duotape.cli_dependencies.unit_active_state", lambda _unit: "inactive")
    assert main(["status", "--json"]) == 0
    assert desktop_notifications == []


def test_a_start_without_a_launcher_is_reported_and_leaves_nothing_behind(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    system = FakeSystem(paths)
    dependencies = system.dependencies()
    dependencies.find_launcher = no_launcher
    assert main(["start", "--title", "Board call"], dependencies) == 1
    assert "cannot find the duotape command" in capsys.readouterr().err
    assert system.notifications == ["duotape could not do that"]
    assert system.started == []
    assert not paths.status_file.exists()
    assert take_session_title(paths) is None


def test_start_while_recording_says_so_on_the_terminal(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="active")
    assert main(["start"], system.dependencies()) == 1
    assert f"duotape: {ALREADY_RECORDING_MESSAGE}\n" in capsys.readouterr().err
    assert system.notifications == ["Already recording"]


def test_start_while_busy_says_so_on_the_terminal(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="activating")
    assert main(["start"], system.dependencies()) == 1
    assert f"duotape: {BUSY_MESSAGE}\n" in capsys.readouterr().err
    assert system.notifications == ["duotape is still starting or saving"]


def test_stop_wait_says_where_the_recording_was_saved(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="active")
    dependencies = system.dependencies()

    def stop_unit_and_finish_saving(unit: str, *, wait: bool) -> None:
        system.stop_unit(unit, wait=wait)
        system.state = "inactive"
        write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "audio", "2026-11-30T10:00", "/r/standup"))

    dependencies.stop_unit = stop_unit_and_finish_saving
    assert main(["stop", "--wait"], dependencies) == 0
    assert capsys.readouterr().out.endswith("saved in /r/standup\n")


KILLED_RECORDER_PROBLEM = "The audio recorder had to be killed; the end of the audio may be missing."
NO_VIDEO_PROBLEM = "No video file was found; look in /r."


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        (SessionStatus(SessionPhase.SAVED, "audio", "t", "/r/x"), "duotape: saved in /r/x"),
        (
            SessionStatus(
                SessionPhase.SAVED, "video", "t", "/r/x", warnings=[KILLED_RECORDER_PROBLEM, NO_VIDEO_PROBLEM]
            ),
            f"duotape: saved in /r/x; with problems: {KILLED_RECORDER_PROBLEM} {NO_VIDEO_PROBLEM}",
        ),
        (
            SessionStatus(SessionPhase.FAILED, "audio", "t", ""),
            "duotape: the recording failed; see 'journalctl --user -u duotape-session'",
        ),
        # The after-session step's report of a crash: the notification says what was recorded is in the folder.
        (
            SessionStatus(SessionPhase.FAILED, "audio", "t", "/r/x"),
            "duotape: the recording failed; see 'journalctl --user -u duotape-session'; the meeting folder is /r/x",
        ),
        (SessionStatus(SessionPhase.CANCELLED, "audio", "t", ""), "duotape: cancelled; nothing was saved"),
        (
            SessionStatus(SessionPhase.CANCELLED, "audio", "t", "", is_discard_requested=True),
            "duotape: discarded; nothing was saved",
        ),
        (
            SessionStatus(
                SessionPhase.CANCELLED, "audio", "t", "/r/x", warnings=DISCARD_ITEMS_LEFT, is_discard_requested=True
            ),
            f"duotape: discarded, with problems: {' '.join(DISCARD_ITEMS_LEFT)}",
        ),
        (None, "duotape: stopped"),
    ],
)
def test_describe_saved_session_says_how_the_session_ended(status: SessionStatus | None, expected: str) -> None:
    assert describe_saved_session(status) == expected


def test_stop_wait_that_times_out_does_not_claim_a_save(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # `duotape stop --wait && rsync …` must not go on while the files are still being written.
    system = FakeSystem(paths, unit_state="deactivating")
    write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "audio", "t", "/r/old"))
    assert main(["stop", "--wait"], system.dependencies()) == 1
    output = capsys.readouterr()
    assert "still saving after" in output.err
    assert "saved in" not in output.out + output.err


def stop_unit_ending_in(system: FakeSystem, paths: RuntimePaths, final_status: SessionStatus) -> Callable[..., None]:
    """Return a stop that leaves the unit inactive and the session's status at ``final_status``."""

    def stop_unit_and_finish(unit: str, *, wait: bool) -> None:
        system.stop_unit(unit, wait=wait)
        system.state = "inactive"
        write_status(paths.status_file, final_status)

    return stop_unit_and_finish


@pytest.mark.parametrize(
    ("final_phase", "expected_exit_code"),
    [(SessionPhase.SAVED, 0), (SessionPhase.CANCELLED, 0), (SessionPhase.FAILED, 1)],
)
def test_stop_wait_exits_1_only_after_a_failed_recording(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], final_phase: SessionPhase, expected_exit_code: int
) -> None:
    system = FakeSystem(paths, unit_state="active")
    dependencies = system.dependencies()
    final_status = SessionStatus(final_phase, "audio", "2026-11-30T10:00", "/r/standup")
    dependencies.stop_unit = stop_unit_ending_in(system, paths, final_status)
    assert main(["stop", "--wait"], dependencies) == expected_exit_code
    output = capsys.readouterr()
    # A failure goes to stderr with its exit code of 1; a result to stdout.
    failure_stream = output.err if final_phase is SessionPhase.FAILED else output.out
    assert describe_saved_session(final_status) in failure_stream


@pytest.mark.parametrize(
    ("final_phase", "expected_exit_code"),
    [(SessionPhase.SAVED, 0), (SessionPhase.FAILED, 1)],
)
def test_stop_wait_while_already_stopping_reports_the_save(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], final_phase: SessionPhase, expected_exit_code: int
) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    final_status = SessionStatus(final_phase, "audio", "2026-11-30T10:00", "/r/standup")
    dependencies = system.dependencies()

    def finish_saving(_seconds: float) -> None:
        system.state = "inactive"
        write_status(paths.status_file, final_status)

    dependencies.sleep = finish_saving
    assert main(["stop", "--wait"], dependencies) == expected_exit_code
    output = capsys.readouterr()
    assert describe_saved_session(final_status) in output.out + output.err
    assert system.stopped == []


def test_stop_while_a_discard_runs_says_discarding(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    discarding_status = SessionStatus(
        SessionPhase.RECORDING, "audio", "2026-11-30T10:00", "/r/standup", is_discard_requested=True
    )
    write_status(paths.status_file, discarding_status)
    assert main(["stop"], system.dependencies()) == 0
    assert capsys.readouterr().out == "duotape: already stopping; discarding the recording\n"
    assert system.stopped == []


@pytest.mark.parametrize(
    ("items_left", "expected_line", "expected_exit_code"),
    [
        ([], "duotape: discarded; nothing was saved", 0),
        (DISCARD_ITEMS_LEFT, f"duotape: discarded, with problems: {' '.join(DISCARD_ITEMS_LEFT)}", 1),
    ],
    ids=["clean", "with-problems"],
)
def test_stop_wait_during_a_discard_reports_the_discard(
    paths: RuntimePaths,
    capsys: pytest.CaptureFixture[str],
    items_left: list[str],
    expected_line: str,
    expected_exit_code: int,
) -> None:
    # A script's `duotape stop --wait && …` must not take a discard for a save, nor one that left files for a clean one.
    system = FakeSystem(paths, unit_state="deactivating")
    discarding_status = SessionStatus(
        SessionPhase.RECORDING, "audio", "2026-11-30T10:00", "/r/standup", is_discard_requested=True
    )
    write_status(paths.status_file, discarding_status)
    discarded_status = dataclasses.replace(
        discarding_status, phase=SessionPhase.CANCELLED, folder="", warnings=items_left
    )
    dependencies = system.dependencies()

    def finish_discarding(_seconds: float) -> None:
        system.state = "inactive"
        write_status(paths.status_file, discarded_status)

    dependencies.sleep = finish_discarding
    assert main(["stop", "--wait"], dependencies) == expected_exit_code
    output = capsys.readouterr()
    assert output.out.startswith("duotape: already stopping; discarding the recording\n")
    # A discard that left something goes to stderr with its exit code of 1, as a failed recording does.
    result_stream = output.err if expected_exit_code else output.out
    assert expected_line in result_stream
    assert "saving" not in output.out + output.err


def test_stop_wait_that_times_out_during_a_discard_says_still_discarding(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    system = FakeSystem(paths, unit_state="deactivating")
    discarding_status = SessionStatus(
        SessionPhase.RECORDING, "audio", "2026-11-30T10:00", "/r/standup", is_discard_requested=True
    )
    write_status(paths.status_file, discarding_status)
    assert main(["stop", "--wait"], system.dependencies()) == 1
    output = capsys.readouterr()
    assert "still discarding after" in output.err
    assert "saving" not in output.out + output.err


def test_stop_help_says_when_wait_exits_1(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["stop", "--help"], FakeSystem(paths).dependencies())
    help_text = " ".join(capsys.readouterr().out.split())
    expected_wait_help = (
        "exit 1 if the recording failed, was discarded with something left behind, or is still saving after 180 s"
    )
    assert expected_wait_help in help_text


def test_toggle_while_busy_says_so_on_the_terminal(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    # The README offers `duotape toggle` as a terminal command; while busy it does nothing, as `start` does.
    system = FakeSystem(paths, unit_state="deactivating")
    assert main(["toggle"], system.dependencies()) == 1
    assert capsys.readouterr().err == f"duotape: {BUSY_MESSAGE}\n"
    assert system.notifications == ["duotape is still starting or saving"]


@pytest.mark.parametrize(
    ("command_line", "expected_level"),
    [
        (["doctor"], logging.WARNING),
        (["status"], logging.WARNING),
        (["transcribe", "x.mka"], logging.WARNING),
        (["_session", "--mode=audio", "--language=en"], logging.INFO),
        (["_after-session"], logging.INFO),
        (["transcribe", "--job", "f"], logging.INFO),
    ],
)
def test_terminal_commands_log_warnings_only(command_line: list[str], expected_level: int) -> None:
    # The units' output goes to the journal, where INFO lines help; on a terminal they only add noise.
    arguments: argparse.Namespace = build_parser().parse_args(command_line)
    assert log_level_for(arguments) == expected_level


def test_ctrl_c_stops_the_transcription_without_a_traceback(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")

    def transcribe_until_interrupted(*_arguments: object, **_options: object) -> Path:
        raise KeyboardInterrupt

    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe_until_interrupted)
    assert main(["transcribe", str(recording)], FakeSystem(paths).dependencies()) == 130
    standard_error = capsys.readouterr().err
    assert "transcription interrupted; no transcript was written" in standard_error
    assert "Traceback" not in standard_error


@pytest.mark.parametrize("command_line", [["setup-obs"], ["transcribe", "x.mka"]])
def test_terminal_commands_do_not_notify_on_a_config_error(
    paths: RuntimePaths,
    desktop_notifications: list[str],
    capsys: pytest.CaptureFixture[str],
    command_line: list[str],
) -> None:
    system = FakeSystem(paths)
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(command_line, dependencies) == 1
    assert "unknown config key audio.mircophone" in capsys.readouterr().err
    assert system.notifications == []
    assert desktop_notifications == []


@pytest.mark.parametrize("command_line", [["start"], ["transcribe", "--job", "f", "--notify"]])
def test_desktop_commands_still_notify_on_a_config_error(
    paths: RuntimePaths,
    desktop_notifications: list[str],
    capsys: pytest.CaptureFixture[str],
    command_line: list[str],
) -> None:
    system = FakeSystem(paths)
    dependencies = system.dependencies()
    dependencies.load_settings = raise_config_error
    assert main(command_line, dependencies) == 1
    assert "unknown config key audio.mircophone" in capsys.readouterr().err
    assert system.notifications == ["duotape could not do that"]
    assert desktop_notifications == []


def raise_keyboard_interrupt(*_arguments: object, **_options: object) -> NoReturn:
    raise KeyboardInterrupt


def test_ctrl_c_while_waiting_for_the_call_to_end_prints_one_line(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", raise_keyboard_interrupt)
    command_line = ["transcribe", str(recording), "--wait-for-call-end"]
    assert main(command_line, FakeSystem(paths).dependencies()) == INTERRUPTED_EXIT_CODE
    assert capsys.readouterr().err == f"duotape: {TRANSCRIPTION_INTERRUPTED_MESSAGE}\n"


def test_ctrl_c_during_stop_wait_says_the_save_goes_on(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    # The stop is queued before the wait, so the session saves whether or not anyone waits for it.
    system = FakeSystem(paths, unit_state="active")
    dependencies = system.dependencies()
    states = iter(["active", "deactivating"])
    dependencies.unit_state = lambda _unit: next(states, "deactivating")
    dependencies.sleep = raise_keyboard_interrupt
    assert main(["stop", "--wait"], dependencies) == INTERRUPTED_EXIT_CODE
    assert system.stopped == [(SESSION_UNIT, False)]
    assert capsys.readouterr().err == f"duotape: {STOP_WAIT_INTERRUPTED_MESSAGE}\n"


def test_ctrl_c_in_any_other_command_prints_interrupted(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("duotape.doctor.run_doctor", raise_keyboard_interrupt)
    assert main(["doctor"], FakeSystem(paths).dependencies()) == INTERRUPTED_EXIT_CODE
    assert capsys.readouterr().err == f"duotape: {INTERRUPTED_MESSAGE}\n"


def test_a_stop_before_the_supervisor_starts_ends_without_a_traceback(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # The session unit is stopped by SIGINT. Before the supervisor installs its handler the interrupt reaches main;
    # it must end quietly with the interrupted exit code, which run_and_exit turns into a death by SIGINT (systemd
    # counts that as a clean stop, and an exit code of 130 as a failure).
    dependencies = FakeSystem(paths).dependencies()
    dependencies.load_settings = raise_keyboard_interrupt
    exit_code = main(["_session", "--mode=audio", "--language=en"], dependencies)
    captured = capsys.readouterr()
    assert exit_code == INTERRUPTED_EXIT_CODE
    assert "Traceback" not in captured.err
    assert "interrupted" not in captured.err


@pytest.fixture
def restore_sigint_handler() -> Iterator[None]:
    """Put back pytest's SIGINT handler, which the entry function replaces with the default."""
    sigint_handler = signal.getsignal(signal.SIGINT)
    yield
    signal.signal(signal.SIGINT, sigint_handler)


@pytest.mark.usefixtures("restore_sigint_handler")
def test_an_interrupted_run_ends_by_sigint() -> None:
    # bash goes on to the next command of a loop after an exit code of 130, but stops it after a death by SIGINT.
    signals_sent: list[tuple[int, int, object]] = []

    def record_kill(process_id: int, signal_number: int) -> None:
        signals_sent.append((process_id, signal_number, signal.getsignal(signal.SIGINT)))

    with pytest.raises(SystemExit) as exit_info:
        run_and_exit(lambda: INTERRUPTED_EXIT_CODE, kill=record_kill)
    assert signals_sent == [(os.getpid(), signal.SIGINT, signal.SIG_DFL)]
    # Had the signal been blocked, the exit code would still say why the command ended.
    assert exit_info.value.code == INTERRUPTED_EXIT_CODE


def fail_if_called(*_arguments: object) -> None:
    raise AssertionError("no signal may be sent")


@pytest.mark.parametrize("exit_code", [0, 1])
def test_a_run_that_was_not_interrupted_exits_with_its_code(exit_code: int) -> None:
    run_command_line: Callable[[], int] = lambda: exit_code  # noqa: E731
    with pytest.raises(SystemExit) as exit_info:
        run_and_exit(run_command_line, kill=fail_if_called)
    assert exit_info.value.code == exit_code


def test_an_interrupted_process_dies_by_sigint_after_writing_out_its_output() -> None:
    program = (
        "from duotape.cli import INTERRUPTED_EXIT_CODE, run_and_exit\n"
        "def interrupted_command():\n"
        "    print('duotape: already stopping; saving the recording')\n"
        "    return INTERRUPTED_EXIT_CODE\n"
        "run_and_exit(interrupted_command)\n"
    )
    environment = {**os.environ, "PYTHONPATH": str(SOURCE_DIR)}
    completed = subprocess.run(
        [sys.executable, "-c", program], capture_output=True, text=True, env=environment, timeout=SUBPROCESS_TIMEOUT_S
    )
    assert completed.returncode == -signal.SIGINT
    # Piped stdout is block-buffered; a death by signal would lose the line without an explicit flush.
    assert completed.stdout == "duotape: already stopping; saving the recording\n"


EXEC_KEY_PREFIX = "Exec="
EXEC_STOP_POST_PREFIX = "ExecStopPost="


def without_the_launcher(command: Sequence[str], launcher: Path) -> list[str]:
    """Return a command's arguments after the launcher, checking that the launcher is what it runs."""
    assert command[0] == str(launcher), command
    return list(command[1:])


def launcher_entry_command_lines() -> dict[str, list[str]]:
    """Return each Exec= line of the launcher entry, with a language action, as the arguments it gives duotape."""
    template_text = DESKTOP_ENTRY_TEMPLATE.read_text(encoding="utf-8")
    entry_lines = render_desktop_entry(template_text, LAUNCHER, ["de"]).splitlines()
    exec_values = [line.removeprefix(EXEC_KEY_PREFIX) for line in entry_lines if line.startswith(EXEC_KEY_PREFIX)]
    return {f"launcher entry: {value}": without_the_launcher(shlex.split(value), LAUNCHER) for value in exec_values}


def gnome_shortcut_command_line(trial_desktop: TrialDesktop, installed_launcher: Path) -> list[str]:
    """Install the GNOME shortcut on the trial desktop, and return the arguments its key gives duotape."""
    set_custom_list(trial_desktop.store, "@as []")
    assert main(["gnome-shortcut", "install"]) == 0
    shortcut_command = read_duotape_shortcut_key(trial_desktop.store, "command")
    return without_the_launcher(shlex.split(shortcut_command), installed_launcher)


def session_unit_command_lines() -> dict[str, list[str]]:
    """Return the session unit's command, for the defaults and for every option, and its ExecStopPost command."""
    every_option = argparse.Namespace(mode=VIDEO_MODE, language="de", no_transcribe=True)
    (exec_stop_post,) = [
        value.removeprefix(EXEC_STOP_POST_PREFIX)
        for value in session_properties(LAUNCHER)
        if value.startswith(EXEC_STOP_POST_PREFIX)
    ]
    return {
        "session unit": without_the_launcher(_session_command(argparse.Namespace(), Settings(), LAUNCHER), LAUNCHER),
        "session unit, every option": without_the_launcher(
            _session_command(every_option, Settings(), LAUNCHER), LAUNCHER
        ),
        "session unit's ExecStopPost": without_the_launcher(shlex.split(exec_stop_post), LAUNCHER),
    }


def transcription_unit_command_line(paths: RuntimePaths, tmp_path: Path) -> list[str]:
    """Return the arguments the transcription unit, started after a recording, gives duotape."""
    unit_commands: list[Sequence[str]] = []

    def capture_unit_command(unit: str, command: Sequence[str], **_options: object) -> None:
        unit_commands.append(command)

    launch_transcription_unit(
        tmp_path / "meeting.mka", "en", paths=paths, launcher=LAUNCHER, environment={}, start_unit=capture_unit_command
    )
    (unit_command,) = unit_commands
    return without_the_launcher(unit_command, LAUNCHER)


def listening_copy_unit_command_line(paths: RuntimePaths, tmp_path: Path) -> list[str]:
    """Return the arguments the listening-copy unit, started after a recording, gives duotape."""
    unit_commands: list[Sequence[str]] = []

    def capture_unit_command(unit: str, command: Sequence[str], **_options: object) -> None:
        unit_commands.append(command)

    launch_listening_copy_unit(
        saved_listening_copy_job(tmp_path / "meeting.mka", tmp_path),
        paths=paths,
        launcher=LAUNCHER,
        environment={},
        start_unit=capture_unit_command,
    )
    (unit_command,) = unit_commands
    return without_the_launcher(unit_command, LAUNCHER)


def test_every_command_the_desktop_runs_reports_its_errors_as_notifications(
    paths: RuntimePaths, tmp_path: Path, trial_desktop: TrialDesktop, installed_launcher: Path
) -> None:
    # Nobody reads stderr when the key, the launcher entry or a unit runs duotape. Each line comes from the code that
    # builds it for the desktop, so a new launcher action or unit command is held to this without a change here.
    command_lines = {
        **launcher_entry_command_lines(),
        "GNOME shortcut": gnome_shortcut_command_line(trial_desktop, installed_launcher),
        **session_unit_command_lines(),
        "transcription unit": transcription_unit_command_line(paths, tmp_path),
        "listening-copy unit": listening_copy_unit_command_line(paths, tmp_path),
    }
    assert ["toggle"] in command_lines.values() and ["_after-session"] in command_lines.values()
    silent_command_lines = {
        source: command_line
        for source, command_line in command_lines.items()
        if not notifies_on_error(build_parser().parse_args(command_line))
    }
    assert silent_command_lines == {}


@pytest.mark.parametrize("command_line", [["doctor"], ["status"], ["setup-obs"], ["transcribe", "x.mka"]])
def test_a_command_typed_in_a_terminal_reports_its_errors_there_only(command_line: list[str]) -> None:
    assert not notifies_on_error(build_parser().parse_args(command_line))


SAVED_BODY = "A problem.\n/home/user/Recordings/board-call"
SAVED_NOTIFICATION_ID = 4242


def saved_listening_copy_job(
    recording: Path | None, folder: Path, replaces_id: int = SAVED_NOTIFICATION_ID
) -> ListeningCopyJob:
    """Return a job whose "Saved" notice is the one the supervisor showed under ``replaces_id``."""
    saved_notice = ButtonNotice("Saved 00:42", SAVED_BODY, ICON_APP, Urgency.NORMAL, replaces_id=replaces_id)
    return ListeningCopyJob(recording, folder, saved_notice)


def write_listening_copy_job_file(paths: RuntimePaths, job: ListeningCopyJob) -> Path:
    """Write ``job`` as the supervisor's launch does, and return the job file."""
    job_file_names: list[Path] = []

    def keep_job_file_name(unit: str, command: Sequence[str], **_options: object) -> None:
        job_file_names.append(Path(command[3]))

    launch_listening_copy_unit(job, paths=paths, launcher=LAUNCHER, environment={}, start_unit=keep_job_file_name)
    return job_file_names[0]


def run_listening_copy_command(
    paths: RuntimePaths,
    recording: Path | None,
    *,
    system: FakeSystem | None = None,
    replaces_id: int = SAVED_NOTIFICATION_ID,
    folder: Path | None = None,
) -> tuple[int, list[tuple[str, str, tuple[object, ...]]]]:
    """Run ``_listening-copy`` on a job; return the exit code and the notifications shown.

    The folder is the recording's, made on the spot, unless ``folder`` says otherwise.
    """
    if folder is None:
        assert recording is not None
        folder = recording.parent
    folder.mkdir(parents=True, exist_ok=True)
    job_file = write_listening_copy_job_file(paths, saved_listening_copy_job(recording, folder, replaces_id))
    shown: list[tuple[str, str, tuple[object, ...]]] = []
    dependencies = (system or FakeSystem(paths)).dependencies()
    dependencies.notify = lambda summary, body, *urgency, **_options: shown.append((summary, body, urgency))
    return main(["_listening-copy", "--job", str(job_file)], dependencies), shown


def test_listening_copy_command_writes_the_copy(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    recording = tmp_path / "meeting.mka"
    copy_path = tmp_path / "meeting-listening.opus"
    recordings_given: list[Path] = []

    def write_copy(recording_given: Path, **_options: object) -> Path:
        recordings_given.append(recording_given)
        return copy_path

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", write_copy)
    with caplog.at_level(logging.INFO, logger="duotape"):
        exit_code, shown = run_listening_copy_command(paths, recording)
    assert exit_code == 0
    assert recordings_given == [recording]
    assert shown == []
    assert str(copy_path) in caplog.text


@pytest.mark.parametrize("reason", ["the disk is nearly full", "the disk is nearly full."])
def test_a_failed_listening_copy_is_notified_normally(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: str
) -> None:
    def fail_to_write(*_arguments: object, **_options: object) -> Path:
        raise ListeningCopyError(reason)

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", fail_to_write)
    exit_code, shown = run_listening_copy_command(paths, tmp_path / "meeting.mka")
    assert exit_code == 1
    assert shown == [
        ("No listening copy", "the disk is nearly full. The lossless recording is complete.", (Urgency.NORMAL,))
    ]


@pytest.mark.parametrize("job_text", [None, "not json"])
def test_a_broken_listening_copy_job_is_notified_without_a_path(
    paths: RuntimePaths, tmp_path: Path, job_text: str | None
) -> None:
    job_file = paths.root / "listening-copy-job-broken.json"
    if job_text is not None:
        job_file.write_text(job_text, encoding="utf-8")
    dependencies = FakeSystem(paths).dependencies()
    shown: list[tuple[str, str]] = []
    dependencies.notify = lambda summary, body, *_urgency, **_options: shown.append((summary, body))
    assert main(["_listening-copy", "--job", str(job_file)], dependencies) == 1
    ((summary, body),) = shown
    assert summary == "No listening copy"
    assert str(tmp_path) not in body
    assert body.endswith(". The lossless recording is complete.")


def test_an_unexpected_listening_copy_failure_is_notified_without_a_path(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "board-call" / "meeting.mka"

    def fail_unexpectedly(*_arguments: object, **_options: object) -> Path:
        raise ValueError(f"bad value in {recording}")

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", fail_unexpectedly)
    exit_code, shown = run_listening_copy_command(paths, recording)
    assert exit_code == 1
    ((summary, body, _urgency),) = shown
    assert summary == "No listening copy"
    assert "board-call" not in body and str(tmp_path) not in body


def test_a_made_copy_brings_play_and_open_folder_to_saved(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "board-call"
    folder.mkdir()
    copy = folder / "board-call_mixed.opus"
    copy.write_bytes(b"opus")
    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", lambda _recording, **_options: copy)
    system = FakeSystem(paths)
    exit_code, shown = run_listening_copy_command(paths, folder / "board-call.mka", system=system)
    assert exit_code == 0 and shown == []
    notice, buttons = system.served[0]
    assert notice.replaces_id == 4242 and (notice.summary, notice.body) == ("Saved 00:42", SAVED_BODY)
    assert [(button.label, button.target) for button in buttons] == [("Play", copy), ("Open folder", folder)]


def test_without_two_tracks_saved_gets_open_folder_only(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_if_called(*_arguments: object, **_options: object) -> Path:
        raise AssertionError("no copy is made without a recording")

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", fail_if_called)
    system = FakeSystem(paths)
    exit_code, shown = run_listening_copy_command(paths, None, system=system, folder=tmp_path / "board-call")
    assert exit_code == 0 and shown == []
    ((notice, buttons),) = system.served
    assert notice.replaces_id == 4242
    assert [(button.label, button.target) for button in buttons] == [("Open folder", tmp_path / "board-call")]


def test_a_failed_copy_still_brings_open_folder(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_to_write(*_arguments: object, **_options: object) -> Path:
        raise ListeningCopyError("the disk is nearly full")

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", fail_to_write)
    system = FakeSystem(paths)
    exit_code, shown = run_listening_copy_command(paths, tmp_path / "board-call" / "board-call.mka", system=system)
    assert exit_code == 1
    assert [summary for summary, _body, _urgency in shown] == ["No listening copy"]
    ((_notice, buttons),) = system.served
    assert [button.label for button in buttons] == ["Open folder"]


def test_an_unexpected_failure_still_brings_open_folder(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_unexpectedly(*_arguments: object, **_options: object) -> Path:
        raise ValueError("a bug")

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", fail_unexpectedly)
    system = FakeSystem(paths)
    exit_code, _shown = run_listening_copy_command(paths, tmp_path / "board-call" / "board-call.mka", system=system)
    assert exit_code == 1
    ((_notice, buttons),) = system.served
    assert [button.label for button in buttons] == ["Open folder"]


def test_a_saved_notice_without_an_id_is_not_shown_again(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", lambda _recording, **_options: tmp_path / "x")
    system = FakeSystem(paths)
    exit_code, _shown = run_listening_copy_command(paths, tmp_path / "meeting.mka", system=system, replaces_id=0)
    assert exit_code == 0
    assert system.served == []


def run_listening_copy_command_without_a_saved_notice(
    paths: RuntimePaths, recording: Path, system: FakeSystem
) -> tuple[int, list[str]]:
    """Run ``_listening-copy`` on a job with no "Saved" notice, as the catch-up starts one; return the exit code and
    the summaries of the notifications shown."""
    recording.parent.mkdir(parents=True, exist_ok=True)
    job_file = write_listening_copy_job_file(paths, ListeningCopyJob(recording, recording.parent, saved_notice=None))
    shown: list[str] = []
    dependencies = system.dependencies()
    dependencies.notify = lambda summary, body, *_urgency, **_options: shown.append(summary)
    return main(["_listening-copy", "--job", str(job_file)], dependencies), shown


def test_a_copy_without_a_saved_notice_is_made_quietly_and_serves_no_buttons(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "board-call"
    copy = folder / "board-call_mixed.opus"

    def write_copy(_recording: Path, **_options: object) -> Path:
        copy.write_bytes(b"opus")
        return copy

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", write_copy)
    system = FakeSystem(paths)
    exit_code, shown = run_listening_copy_command_without_a_saved_notice(paths, folder / "board-call.mka", system)
    assert exit_code == 0
    assert shown == [] and system.served == []
    assert copy.exists()


def test_a_failed_copy_without_a_saved_notice_still_says_no_listening_copy(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_to_write(*_arguments: object, **_options: object) -> Path:
        raise ListeningCopyError("the disk is nearly full")

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", fail_to_write)
    system = FakeSystem(paths)
    recording = tmp_path / "board-call" / "board-call.mka"
    exit_code, shown = run_listening_copy_command_without_a_saved_notice(paths, recording, system)
    assert exit_code == 1
    assert shown == ["No listening copy"] and system.served == []


def test_a_copy_gone_before_the_buttons_gets_open_folder_only(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The meeting folder was renamed while the copy was written, so the path write_listening_copy returned is stale.
    folder = tmp_path / "board-call"
    monkeypatch.setattr(
        "duotape.listening_copy.write_listening_copy", lambda _recording, **_options: folder / "gone_mixed.opus"
    )
    system = FakeSystem(paths)
    run_listening_copy_command(paths, folder / "board-call.mka", system=system)
    ((_notice, buttons),) = system.served
    assert [button.label for button in buttons] == ["Open folder"]


def test_a_folder_renamed_before_the_buttons_serves_nothing(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    folder = tmp_path / "board-call"

    def write_copy_while_the_folder_is_renamed(_recording: Path, **_options: object) -> Path:
        folder.rename(tmp_path / "renamed")
        return folder / "board-call_mixed.opus"

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", write_copy_while_the_folder_is_renamed)
    system = FakeSystem(paths)
    exit_code, _shown = run_listening_copy_command(paths, folder / "board-call.mka", system=system)
    assert exit_code == 0
    assert system.served == []


def test_an_unreadable_job_serves_no_buttons(paths: RuntimePaths) -> None:
    job_file = paths.root / "listening-copy-job-broken.json"
    job_file.write_text("not json", encoding="utf-8")
    system = FakeSystem(paths)
    assert main(["_listening-copy", "--job", str(job_file)], system.dependencies()) == 1
    assert system.served == []


def test_the_no_listening_copy_notice_shows_the_warning_icon(paths: RuntimePaths, tmp_path: Path) -> None:
    job_file = write_listening_copy_job_file(paths, saved_listening_copy_job(tmp_path / "meeting.mka", tmp_path))
    icons_shown: list[str] = []
    dependencies = FakeSystem(paths).dependencies()
    dependencies.notify = lambda summary, body, urgency=Urgency.NORMAL, *, icon=ICON_APP: icons_shown.append(icon)
    assert main(["_listening-copy", "--job", str(job_file)], dependencies) == 1
    assert icons_shown == [ICON_WARNING]


@pytest.mark.parametrize("unit_state", ["active", "activating"])
def test_the_notices_that_are_not_failures_show_the_app_icon(paths: RuntimePaths, unit_state: str) -> None:
    system = FakeSystem(paths, unit_state=unit_state)
    assert main(["start"], system.dependencies()) == 1
    assert system.notification_icons == [ICON_APP]


def test_a_stop_signal_during_the_listening_copy_leaves_no_part_file(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    previous_stop_signal_handler: Callable[[int, object], None],
) -> None:
    # systemd stops the unit with SIGTERM at logout or shutdown. Python's default action ends the process at once,
    # which used to leave a hidden, playable part of the meeting in its folder.
    folder = tmp_path / "meeting"
    folder.mkdir(mode=0o700)
    recording = folder / "meeting.mka"
    recording.write_bytes(b"not really matroska")
    real_write_listening_copy = listening_copy.write_listening_copy

    def stopped_mid_encode(command: list[str], **options: Any) -> subprocess.CompletedProcess[str]:
        output_descriptor = options["pass_fds"][-1]
        os.write(output_descriptor, b"half a copy")
        os.kill(os.getpid(), signal.SIGTERM)
        # Not reached: the SIGTERM handler raises SystemExit first. A finished ffmpeg run would return this.
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    def write_copy_stopped_mid_encode(recording_given: Path) -> Path:
        return real_write_listening_copy(recording_given, run=stopped_mid_encode, free_space_gb=lambda _folder: 100)

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", write_copy_stopped_mid_encode)
    with pytest.raises(SystemExit) as exit_info:
        run_listening_copy_command(paths, recording)
    assert exit_info.value.code == 128 + signal.SIGTERM
    assert [path.name for path in folder.iterdir()] == [recording.name]
    assert signal.getsignal(signal.SIGTERM) is previous_stop_signal_handler


def started_units(system: FakeSystem) -> list[str]:
    return [unit for unit, _command in system.started]


def test_a_launcher_start_also_starts_the_resident(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    assert (
        main(["start", "--from-launcher", "--audio-only"], system.dependencies(Settings(launcher_stay_in_tray=True)))
        == 0
    )
    assert started_units(system) == [SESSION_UNIT, TRAY_UNIT]
    assert system.started[1][1] == [str(LAUNCHER), "_tray"]
    assert system.launch_notices == []


def test_stay_in_tray_false_leaves_no_resident(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    assert main(["start", "--from-launcher"], system.dependencies(Settings(launcher_stay_in_tray=False))) == 0
    assert started_units(system) == [SESSION_UNIT]


def test_the_key_and_a_terminal_start_never_start_the_resident(paths: RuntimePaths) -> None:
    key = FakeSystem(paths)
    assert main(["toggle"], key.dependencies(Settings(launcher_stay_in_tray=True))) == 0
    assert started_units(key) == [SESSION_UNIT]
    terminal = FakeSystem(paths)
    assert main(["start"], terminal.dependencies(Settings(launcher_stay_in_tray=True))) == 0
    assert started_units(terminal) == [SESSION_UNIT]


@pytest.mark.parametrize("state", ["active", "activating", "deactivating"])
def test_a_refused_launcher_start_leaves_no_resident(paths: RuntimePaths, state: str) -> None:
    system = FakeSystem(paths, unit_state=state)
    assert main(["start", "--from-launcher"], system.dependencies()) == 1
    assert started_units(system) == []


def test_a_failed_launcher_start_leaves_no_resident(paths: RuntimePaths) -> None:
    system = FakeSystem(paths)
    attempted_units: list[str] = []

    def refuse_only_the_session(unit: str, command: Sequence[str], **options: object) -> None:
        attempted_units.append(unit)
        if unit == SESSION_UNIT:
            raise UnitError("could not start duotape-session: refused")
        system.start_unit(unit, command, **options)

    dependencies = dataclasses.replace(system.dependencies(), start_unit=refuse_only_the_session)
    assert main(["start", "--from-launcher"], dependencies) == 1
    assert attempted_units == [SESSION_UNIT]
    assert system.tray_state == "inactive"


def test_the_resident_command_runs_the_resident(paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch) -> None:
    from duotape import resident_runtime

    calls: list[tuple[object, ...]] = []

    def fake_run_resident(settings_path: object, runtime_paths: RuntimePaths, launcher: Path) -> int:
        calls.append((settings_path, runtime_paths, launcher))
        return 7

    monkeypatch.setattr(resident_runtime, "run_resident", fake_run_resident)
    assert main(["_tray"], FakeSystem(paths).dependencies()) == 7
    assert calls == [(None, paths, LAUNCHER)]


def test_tray_commands_are_desktop_commands_and_the_resident_logs_at_info() -> None:
    assert notifies_on_error(build_parser().parse_args(["tray"]))
    assert notifies_on_error(build_parser().parse_args(["_tray"]))
    assert log_level_for(build_parser().parse_args(["_tray"])) == logging.INFO


# --- the catch-up of missed work --------------------------------------------------------------------------------------


def test_the_catch_up_command_runs_the_catch_up_with_the_command_lines_settings_and_session_state(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from duotape import catch_up

    caught_up: list[catch_up.CatchUpDependencies] = []

    def fake_run_catch_up(dependencies: catch_up.CatchUpDependencies) -> int:
        caught_up.append(dependencies)
        return 0

    monkeypatch.setattr(catch_up, "run_catch_up", fake_run_catch_up)
    settings = Settings(language="de")
    assert main(["_catch-up"], FakeSystem(paths, unit_state="deactivating").dependencies(settings)) == 0
    (dependencies,) = caught_up
    assert dependencies.load_settings() is settings
    assert dependencies.read_session_state() == "deactivating"


def test_the_catch_up_command_is_hidden_logs_at_info_and_never_notifies(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # It runs in a unit of its own; it shows nothing, even when it fails.
    assert "_catch-up" not in help_text_of(["--help"], paths, capsys)
    catch_up_arguments = build_parser().parse_args(["_catch-up"])
    assert log_level_for(catch_up_arguments) == logging.INFO
    assert not notifies_on_error(catch_up_arguments)


def test_the_catch_up_units_command_is_one_the_command_line_takes() -> None:
    from duotape.catch_up import catch_up_command

    launcher, *command_line = catch_up_command(LAUNCHER)
    assert launcher == str(LAUNCHER)
    assert build_parser().parse_args(command_line).command == "_catch-up"


# --- the marks of work due ----------------------------------------------------------------------------------------


def mark_due(recording: Path, kind: DueKind, attempts: int = 0) -> None:
    """Mark a job's work due on ``recording``, as the supervisor does before it starts the job."""
    language = "en" if kind is DueKind.TRANSCRIPT else None
    write_due_mark(recording.parent, kind, DueMark(recording.name, language=language, attempts=attempts))


def attempts_on(recording: Path, kind: DueKind) -> int | None:
    """Return the attempts counted on the mark of ``recording``'s folder, or None when it has no mark."""
    reading = read_due_mark(recording.parent, kind)
    assert reading is None or isinstance(reading, DueMark)
    return None if reading is None else reading.attempts


# What the managers say, and whether the stopped job's mark stays: only a stop by hand ends the work for good.
MANAGER_ANSWERS_AND_MARK_KEPT = [
    (ManagerStopState.STOPPING, True),  # a logout or a power-off: the catch-up starts the job again
    (ManagerStopState.CANNOT_TELL, True),  # owed work is worth more than a job stopped by hand coming back once
    (ManagerStopState.NOT_STOPPING, False),  # stopped by hand: it stays stopped
]


def receive_sigterm(*_arguments: object, **_options: object) -> Path:
    """Stand in for a step of a job that its unit's stop signal interrupts."""
    os.kill(os.getpid(), signal.SIGTERM)
    raise AssertionError("the stop signal did not end the job")


def fail_with_a_read_only_folder(*_arguments: object) -> None:
    raise PermissionError(13, "Permission denied", "/home/user/Recordings/2026-12-02_0936_board-call")


def fail_with_a_bug(*_arguments: object) -> None:
    raise RuntimeError("a bug in the mark")


# What counting or removing a mark can fail with: an I/O error, which names the folder, or anything else, a bug.
MARK_FAILURES = [fail_with_a_read_only_folder, fail_with_a_bug]


def listening_copy_recording(tmp_path: Path) -> Path:
    """Return the recording of a meeting folder made on the spot, its listening copy marked due."""
    folder = tmp_path / "2026-12-02_0936_board-call"
    folder.mkdir()
    recording = folder / "2026-12-02_0936_board-call.mka"
    recording.write_bytes(b"flac")
    mark_due(recording, DueKind.LISTENING_COPY)
    return recording


def test_the_listening_copy_counts_an_attempt_before_the_mix_and_clears_it_before_saved(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = listening_copy_recording(tmp_path)
    copy = recording.with_name("2026-12-02_0936_board-call_mixed.opus")
    seen: list[str] = []

    def write_copy(recording_given: Path, **_options: object) -> Path:
        seen.append(f"mix ({attempts_on(recording_given, DueKind.LISTENING_COPY)})")
        copy.write_bytes(b"opus")
        return copy

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", write_copy)
    system = FakeSystem(paths)

    def serve_and_note(notice: ButtonNotice, _buttons: Sequence[NoticeButton]) -> bool:
        seen.append(f"{notice.summary} ({attempts_on(recording, DueKind.LISTENING_COPY)})")
        return True

    system.serve_buttons = serve_and_note  # type: ignore[method-assign]
    exit_code, _shown = run_listening_copy_command(paths, recording, system=system)
    assert exit_code == 0
    assert seen == ["mix (1)", "Saved 00:42 (None)"]


@pytest.mark.parametrize("failure", [ListeningCopyError("the disk is nearly full"), ValueError("a bug")])
def test_a_failed_listening_copy_clears_its_mark_and_says_so(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    recording = listening_copy_recording(tmp_path)

    def fail_to_write(*_arguments: object, **_options: object) -> Path:
        raise failure

    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", fail_to_write)
    system = FakeSystem(paths)
    attempts_at_the_notice: list[int | None] = []
    dependencies = system.dependencies()

    def notify_and_note(summary: str, *_arguments: object, **_options: object) -> None:
        attempts_at_the_notice.append(attempts_on(recording, DueKind.LISTENING_COPY))
        system.notifications.append(summary)

    dependencies.notify = notify_and_note
    job_file = write_listening_copy_job_file(paths, saved_listening_copy_job(recording, recording.parent))
    assert main(["_listening-copy", "--job", str(job_file)], dependencies) == 1
    assert system.notifications == ["No listening copy"]
    assert attempts_at_the_notice == [None]


@pytest.mark.parametrize(("manager_stop_state", "is_mark_kept"), MANAGER_ANSWERS_AND_MARK_KEPT)
def test_a_stop_signal_during_the_listening_copy_keeps_its_mark_counted_unless_stopped_by_hand(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    previous_stop_signal_handler: Callable[[int, object], None],
    manager_stop_state: ManagerStopState,
    is_mark_kept: bool,
) -> None:
    recording = listening_copy_recording(tmp_path)
    system = FakeSystem(paths)
    system.manager_stop_state = manager_stop_state
    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", receive_sigterm)
    with pytest.raises(SystemExit) as stop:
        run_listening_copy_command(paths, recording, system=system)
    assert stop.value.code == 128 + signal.SIGTERM
    assert attempts_on(recording, DueKind.LISTENING_COPY) == (1 if is_mark_kept else None)
    assert system.manager_stop_questions == 1
    assert system.notifications == [] and system.served == []


def sigterm_while_asking_the_managers() -> ManagerStopState:
    """Stand in for the managers' check, interrupted by a second stop signal (a stop asked for twice)."""
    os.kill(os.getpid(), signal.SIGTERM)
    raise AssertionError("the second stop signal did not end the check")


def test_a_second_stop_signal_during_the_listening_copys_check_keeps_its_mark(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    previous_stop_signal_handler: Callable[[int, object], None],
) -> None:
    # As in the transcription: the check runs while the stop signal still ends the job the same way.
    recording = listening_copy_recording(tmp_path)
    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", receive_sigterm)
    system = FakeSystem(paths)
    system.read_manager_stop_state = sigterm_while_asking_the_managers  # type: ignore[method-assign]
    with pytest.raises(SystemExit) as stop:
        run_listening_copy_command(paths, recording, system=system)
    assert stop.value.code == 128 + signal.SIGTERM
    assert attempts_on(recording, DueKind.LISTENING_COPY) == 1
    assert signal.getsignal(signal.SIGTERM) is previous_stop_signal_handler


def test_a_buttons_only_job_leaves_a_mark_in_its_folder_alone(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = listening_copy_recording(tmp_path)
    exit_code, _shown = run_listening_copy_command(paths, None, folder=recording.parent)
    assert exit_code == 0
    assert attempts_on(recording, DueKind.LISTENING_COPY) == 0


@pytest.mark.parametrize("mark_failure", MARK_FAILURES)
def test_a_listening_copy_mark_that_cannot_be_counted_or_cleared_does_not_change_the_copy(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mark_failure: Callable[..., None],
) -> None:
    recording = listening_copy_recording(tmp_path)
    copy = recording.with_name("2026-12-02_0936_board-call_mixed.opus")
    copy.write_bytes(b"opus")
    monkeypatch.setattr("duotape.listening_copy.write_listening_copy", lambda _recording, **_options: copy)
    monkeypatch.setattr("duotape.job_marks.count_attempt", mark_failure)
    monkeypatch.setattr("duotape.job_marks.clear_due_mark", mark_failure)
    system = FakeSystem(paths)
    with caplog.at_level(logging.WARNING, logger="duotape"):
        exit_code, shown = run_listening_copy_command(paths, recording, system=system)
    assert exit_code == 0 and shown == []
    assert [button.label for button in system.served[0][1]] == ["Play", "Open folder"]
    assert "cannot count an attempt on the listening-copy mark" in caplog.text
    assert "cannot remove the listening-copy mark" in caplog.text
