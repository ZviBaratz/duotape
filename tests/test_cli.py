from __future__ import annotations

import argparse
import contextlib
import logging
import os
import shlex
import signal
import subprocess
import sys
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import NoReturn

import pytest

from duotape.button_notice import ButtonNotice, NoticeButton
from duotape.cli import (
    INTERRUPTED_MESSAGE,
    STOP_WAIT_INTERRUPTED_MESSAGE,
    TRANSCRIPTION_INTERRUPTED_MESSAGE,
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
from duotape.listening_copy_job import ListeningCopyJob, launch_listening_copy_unit
from duotape.notifications import Urgency
from duotape.package_data import DESKTOP_ENTRY_TEMPLATE, ICON_APP
from duotape.recording_commands import _session_command
from duotape.runtime_paths import RuntimePaths
from duotape.session_dependencies import SessionRequest
from duotape.session_request import take_session_title
from duotape.session_state import SessionPhase, SessionStatus, write_status
from duotape.session_wait import INTERRUPTED_EXIT_CODE, describe_saved_session
from duotape.systemd_units import SESSION_UNIT, TRAY_UNIT, ManagerStopState, session_properties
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


def help_text_of(arguments: list[str], paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> str:
    """Return the output of ``duotape`` run with ``arguments`` (a ``--help``), on one line of single spaces."""
    with pytest.raises(SystemExit) as exit_info:
        main(arguments, FakeSystem(paths).dependencies())
    assert exit_info.value.code == 0
    return " ".join(capsys.readouterr().out.split())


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


def test_the_session_takes_a_missing_title_as_the_default(paths: RuntimePaths) -> None:
    assert take_session_title(paths) is None


def test_transcribe_needs_a_recording_or_a_job(paths: RuntimePaths) -> None:
    with pytest.raises(SystemExit):
        main(["transcribe"], FakeSystem(paths).dependencies())


def test_the_session_reads_its_title_from_the_private_file(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch
) -> None:
    from duotape import session, session_runtime

    requests: list[SessionRequest] = []

    class SupervisorThatRecordsItsRequest:
        def __init__(self, request: SessionRequest, *_arguments: object) -> None:
            requests.append(request)

        def run(self) -> int:
            return 0

    monkeypatch.setattr(session, "SessionSupervisor", SupervisorThatRecordsItsRequest)
    monkeypatch.setattr(session_runtime, "production_dependencies", lambda *_arguments: None)
    system = FakeSystem(paths)
    main(["start", "--title", "Board call", "--audio-only"], system.dependencies())
    _unit, command = system.started[0]
    assert main(command[1:], system.dependencies()) == 0
    (request,) = requests
    assert request.title == "Board call" and request.mode == "audio"
    assert not paths.session_request_file.exists()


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
    from duotape.catch_up_unit import catch_up_command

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


def sigterm_while_asking_the_managers() -> ManagerStopState:
    """Stand in for the managers' check, interrupted by a second stop signal (a stop asked for twice)."""
    os.kill(os.getpid(), signal.SIGTERM)
    raise AssertionError("the second stop signal did not end the check")
