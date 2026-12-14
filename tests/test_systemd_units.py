from __future__ import annotations

import dataclasses
import re
import signal
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

from duotape import systemd_units
from duotape.folder_identity import FolderIdentity, read_folder_identity
from duotape.systemd_units import (
    LISTENING_COPY_UNIT_PREFIX,
    OBS_UNIT,
    SESSION_STOP_TIMEOUT_S,
    SESSION_UNIT,
    SYSTEMCTL_TIMEOUT_S,
    TRANSCRIBE_UNIT_PREFIX,
    TRAY_UNIT,
    ManagerStopState,
    UnitError,
    build_systemd_run_command,
    is_refused_unit_running,
    is_unit_gone,
    is_unit_loaded,
    job_unit_name,
    session_properties,
    signal_unit,
    signal_unit_command,
    start_transient_unit,
    stop_unit_command,
    tray_unit_properties,
    unit_active_state,
    unit_invocation_id,
    unit_main_pid,
)


def test_build_systemd_run_command() -> None:
    command = build_systemd_run_command(
        SESSION_UNIT,
        ["/opt/duotape/bin/duotape", "_session", "--mode", "audio"],
        properties=["KillSignal=SIGINT", "TimeoutStopSec=60"],
        environment={"WAYLAND_DISPLAY": "wayland-0", "HOME": "/home/x"},
        description="duotape recording",
    )
    assert command[:5] == ["systemd-run", "--user", "--unit=duotape-session", "--collect", "--quiet"]
    assert "--expand-environment=no" in command  # a title like "$HOME" must reach the session as typed
    assert "--description=duotape recording" in command
    property_values = [command[index + 1] for index, argument in enumerate(command) if argument == "-p"]
    assert property_values == ["UMask=0077", "KillSignal=SIGINT", "TimeoutStopSec=60"]
    assert "--setenv=WAYLAND_DISPLAY=wayland-0" in command
    assert not any(argument.startswith("--setenv=HOME") for argument in command)
    separator_index = command.index("--")
    assert command[separator_index + 1 :] == ["/opt/duotape/bin/duotape", "_session", "--mode", "audio"]


def test_every_unit_runs_with_a_private_umask() -> None:
    # OBS is started by the systemd user manager, not by duotape, so it does not inherit duotape's own umask: without
    # this property it created the video file group-readable (2026-11-24).
    for unit in (SESSION_UNIT, OBS_UNIT, f"{TRANSCRIBE_UNIT_PREFIX}1"):
        command = build_systemd_run_command(unit, ["true"], properties=[], environment={}, description="any unit")
        property_values = [command[index + 1] for index, argument in enumerate(command) if argument == "-p"]
        assert property_values == ["UMask=0077"]


def test_session_properties_has_exec_stop_post() -> None:
    properties = session_properties(Path("/opt/duotape/bin/duotape"))
    assert "KillMode=control-group" in properties
    assert "KillSignal=SIGINT" in properties
    assert f"TimeoutStopSec={SESSION_STOP_TIMEOUT_S}" in properties
    assert "ExecStopPost=/opt/duotape/bin/duotape _after-session" in properties


def test_the_session_ends_with_the_desktop_session() -> None:
    properties = session_properties(Path("/opt/duotape/bin/duotape"))
    assert {"PartOf=graphical-session.target", "After=graphical-session.target"} <= set(properties)


def test_session_properties_quote_launcher_with_spaces() -> None:
    properties = session_properties(Path("/opt/my apps/bin/duotape"))
    assert 'ExecStopPost="/opt/my apps/bin/duotape" _after-session' in properties


def test_stop_unit_command_blocks_only_when_asked() -> None:
    assert stop_unit_command(SESSION_UNIT, wait=False) == ["systemctl", "--user", "stop", "--no-block", SESSION_UNIT]
    assert stop_unit_command(SESSION_UNIT, wait=True) == ["systemctl", "--user", "stop", SESSION_UNIT]


def test_signal_unit_command_signals_every_process_of_the_unit() -> None:
    # A unit's stop sends its kill signal once; this sends it again, to every process of the unit, as the stop does.
    assert signal_unit_command(OBS_UNIT, signal.SIGINT) == ["systemctl", "--user", "kill", "--signal=SIGINT", OBS_UNIT]


@pytest.mark.parametrize(
    ("read_unit_property", "property_name"),
    [
        (unit_active_state, "ActiveState"),
        (unit_invocation_id, "InvocationID"),
        (is_unit_loaded, "LoadState"),
        (is_unit_gone, "LoadState"),
        (unit_main_pid, "MainPID"),
    ],
)
def test_each_unit_property_is_read_with_systemctl_show(
    monkeypatch: pytest.MonkeyPatch, read_unit_property: Callable[[str], object], property_name: str
) -> None:
    asked: list[list[str]] = []

    def answer(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        asked.append(list(arguments))
        return subprocess.CompletedProcess(arguments, 0, stdout="", stderr="")

    monkeypatch.setattr(systemd_units, "_run_systemctl", answer)
    read_unit_property(OBS_UNIT)
    assert asked == [["systemctl", "--user", "show", f"--property={property_name}", "--value", "duotape-obs.service"]]


def test_a_refused_signal_keeps_systemds_own_words(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            arguments, 1, stdout="", stderr="Failed to kill unit: No main process to kill"
        )

    monkeypatch.setattr(systemd_units, "_run_systemctl", refuse)
    with pytest.raises(UnitError, match="could not signal duotape-obs: Failed to kill unit"):
        signal_unit(OBS_UNIT, signal.SIGINT)


def test_parse_main_pid_reads_the_pid_and_none_for_zero_or_empty() -> None:
    from duotape.systemd_units import parse_main_pid

    assert parse_main_pid("4242\n") == 4242
    assert parse_main_pid("0\n") is None
    assert parse_main_pid("") is None


def test_a_unit_gets_the_users_xdg_folders() -> None:
    # Set only in a shell profile, they gave the CLI one config and the units another, and OBS a different config
    # folder from the one setup-obs wrote.
    environment = {"XDG_CONFIG_HOME": "/home/user/.cfg", "XDG_DATA_HOME": "/home/user/.data", "HOME": "/home/user"}
    command = build_systemd_run_command(
        SESSION_UNIT, ["duotape", "_session"], properties=[], environment=environment, description="test"
    )
    assert "--setenv=XDG_CONFIG_HOME=/home/user/.cfg" in command
    assert "--setenv=XDG_DATA_HOME=/home/user/.data" in command
    assert not any(argument.startswith("--setenv=HOME=") for argument in command)


def test_a_systemd_too_old_for_duotape_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    # systemd-run before 254 rejects --expand-environment, and the user saw only systemd-run's own complaint.
    def reject_the_option(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        rejection = "systemd-run: unrecognized option '--expand-environment=no'\n"
        return subprocess.CompletedProcess(arguments, 1, stdout="", stderr=rejection)

    monkeypatch.setattr(systemd_units, "_run_systemctl", reject_the_option)
    with pytest.raises(UnitError, match="needs systemd 254 or later; this system has 252"):
        start_transient_unit(
            SESSION_UNIT,
            ["duotape"],
            properties=[],
            environment={},
            description="test",
            read_systemd_version=lambda: 252,
        )


def test_another_unit_failure_keeps_systemds_own_words(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(
            arguments, 1, stdout="", stderr="Unit duotape-session.service already exists."
        )

    monkeypatch.setattr(systemd_units, "_run_systemctl", refuse)
    with pytest.raises(UnitError, match="already exists"):
        start_transient_unit(
            SESSION_UNIT,
            ["duotape"],
            properties=[],
            environment={},
            description="test",
            read_systemd_version=lambda: 259,
        )


def test_an_empty_variable_is_not_passed_to_a_unit() -> None:
    # OBS takes an empty XDG_CONFIG_HOME as a folder named "", and would use /obs-studio.
    environment = {"XDG_CONFIG_HOME": "", "XDG_DATA_HOME": "/home/user/.data"}
    command = build_systemd_run_command(
        SESSION_UNIT, ["duotape", "_session"], properties=[], environment=environment, description="test"
    )
    assert not any(argument.startswith("--setenv=XDG_CONFIG_HOME") for argument in command)
    assert "--setenv=XDG_DATA_HOME=/home/user/.data" in command


@pytest.mark.parametrize(("load_state", "is_loaded"), [("loaded", True), ("not-found", False), ("", False)])
def test_a_unit_is_loaded_until_systemd_lets_go_of_it(
    monkeypatch: pytest.MonkeyPatch, load_state: str, is_loaded: bool
) -> None:
    # A failed unit with OBS still in its cgroup stays loaded, and its name cannot be used for a new unit.
    asked: list[list[str]] = []

    def answer(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        asked.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout=f"{load_state}\n", stderr="")

    monkeypatch.setattr(systemd_units, "_run_systemctl", answer)
    assert systemd_units.is_unit_loaded("duotape-obs") is is_loaded
    assert asked == [["systemctl", "--user", "show", "--property=LoadState", "--value", "duotape-obs.service"]]


@pytest.mark.parametrize(
    ("load_state", "is_gone"),
    [("not-found", True), ("loaded", False), ("", False)],
    ids=["not-found", "loaded", "empty"],
)
def test_a_unit_is_gone_only_when_systemd_reports_it_not_found(
    monkeypatch: pytest.MonkeyPatch, load_state: str, is_gone: bool
) -> None:
    # A failed unit with OBS still in its cgroup stays loaded, so it is not gone.
    def answer(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, stdout=f"{load_state}\n", stderr="")

    monkeypatch.setattr(systemd_units, "_run_systemctl", answer)
    assert is_unit_gone(OBS_UNIT) is is_gone


def test_a_failed_systemctl_never_reads_as_a_unit_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    # With the bus or the manager gone, systemctl prints nothing and exits with an error: that is no answer.
    def fail(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 1, stdout="", stderr="Failed to connect to bus: No medium found")

    monkeypatch.setattr(systemd_units, "_run_systemctl", fail)
    with pytest.raises(
        UnitError, match="could not ask whether duotape-obs is gone: Failed to connect to bus"
    ) as raised:
        is_unit_gone(OBS_UNIT)
    assert "systemctl" not in str(raised.value)


def test_a_systemd_run_that_does_not_answer_is_named_without_its_command_line(monkeypatch: pytest.MonkeyPatch) -> None:
    # The whole command line made a long notification, with the job file's path and every variable passed on.
    unit = f"{LISTENING_COPY_UNIT_PREFIX}1"

    def never_answer(arguments: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(arguments, SYSTEMCTL_TIMEOUT_S)

    monkeypatch.setattr(systemd_units.subprocess, "run", never_answer)
    with pytest.raises(UnitError) as raised:
        start_transient_unit(
            unit,
            [
                "/opt/duotape/bin/duotape",
                "_listening-copy",
                "--job",
                "/run/user/1000/duotape/listening-copy-job-1.json",
            ],
            properties=[],
            environment={"WAYLAND_DISPLAY": "wayland-0"},
            description="duotape listening copy",
        )
    assert str(raised.value) == f"could not start {unit}: systemd-run did not answer within {SYSTEMCTL_TIMEOUT_S} s"


def test_the_invocation_id_comes_from_systemctl_show(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    def answer(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        asked.append(arguments)
        return subprocess.CompletedProcess(arguments, 0, stdout="0123456789abcdef0123456789abcdef\n", stderr="")

    monkeypatch.setattr(systemd_units, "_run_systemctl", answer)
    assert systemd_units.unit_invocation_id("duotape-session") == "0123456789abcdef0123456789abcdef"
    assert asked == [["systemctl", "--user", "show", "--property=InvocationID", "--value", "duotape-session.service"]]


def test_a_unit_that_has_no_invocation_has_no_invocation_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        systemd_units, "_run_systemctl", lambda arguments: subprocess.CompletedProcess(arguments, 0, "\n", "")
    )
    assert systemd_units.unit_invocation_id("duotape-session") is None


def test_the_tray_unit_ends_with_the_login_and_restarts_after_a_crash() -> None:
    assert TRAY_UNIT == "duotape-tray"
    assert tray_unit_properties() == [
        "PartOf=graphical-session.target",
        "After=graphical-session.target",
        "Restart=on-failure",
        "RestartSec=2",
        "StartLimitBurst=3",
        "StartLimitIntervalSec=60",
    ]
    command = build_systemd_run_command(
        TRAY_UNIT,
        ["/opt/duotape/bin/duotape", "_tray"],
        properties=tray_unit_properties(),
        environment={},
        description="duotape tray",
    )
    assert "--collect" in command
    assert "UMask=0077" in command
    assert "Restart=on-failure" in command


# A meeting folder's name, from its start and its title "Board call"; no job unit's name may hold any of it.
MEETING_FOLDER_NAME = "2026-11-26_1000_board-call"
MEETING_TITLE = "Board call"
# The wall clock a fallback name is made from, in seconds since the epoch.
FALLBACK_NOW_S = 1_800_000_000.5
# The characters systemd allows in a unit name (systemd.unit(5)), without the "@" of templates.
UNIT_NAME_PATTERN = re.compile(r"[A-Za-z0-9:_.\\-]+")


def make_meeting_folder(parent: Path, name: str = MEETING_FOLDER_NAME) -> Path:
    folder = parent / name
    folder.mkdir(mode=0o700)
    return folder


def test_a_folder_gets_the_same_job_unit_name_every_time(tmp_path: Path) -> None:
    folder = make_meeting_folder(tmp_path)
    first_name = job_unit_name(TRANSCRIBE_UNIT_PREFIX, folder, wall_clock=lambda: FALLBACK_NOW_S)
    second_name = job_unit_name(TRANSCRIBE_UNIT_PREFIX, folder, wall_clock=lambda: FALLBACK_NOW_S + 60)
    assert first_name == second_name
    assert first_name.startswith(TRANSCRIBE_UNIT_PREFIX)
    assert UNIT_NAME_PATTERN.fullmatch(first_name)


def test_two_folders_get_two_job_unit_names(tmp_path: Path) -> None:
    first_folder = make_meeting_folder(tmp_path)
    second_folder = make_meeting_folder(tmp_path, "2026-11-26_1100_board-call")
    assert job_unit_name(TRANSCRIBE_UNIT_PREFIX, first_folder) != job_unit_name(TRANSCRIBE_UNIT_PREFIX, second_folder)


def test_a_renamed_folder_keeps_its_job_unit_name(tmp_path: Path) -> None:
    folder = make_meeting_folder(tmp_path)
    name_before = job_unit_name(LISTENING_COPY_UNIT_PREFIX, folder)
    renamed_folder = folder.rename(tmp_path / "2026-11-26_1000_budget-review")
    assert job_unit_name(LISTENING_COPY_UNIT_PREFIX, renamed_folder) == name_before


def test_a_job_unit_name_holds_nothing_of_the_folders_name(tmp_path: Path) -> None:
    # Every local user can read which unit a process runs in (its cgroup), as they can read its arguments.
    folder = make_meeting_folder(tmp_path)
    unit = job_unit_name(TRANSCRIBE_UNIT_PREFIX, folder)
    suffix = unit.removeprefix(TRANSCRIBE_UNIT_PREFIX)
    assert "board" not in suffix.lower() and MEETING_TITLE not in unit


def test_an_unreadable_folder_gets_a_job_unit_name_from_the_time(tmp_path: Path) -> None:
    def refuse_to_open(_folder: Path) -> FolderIdentity:
        raise PermissionError(13, "Permission denied", str(tmp_path / MEETING_FOLDER_NAME))

    unit = job_unit_name(
        TRANSCRIBE_UNIT_PREFIX,
        tmp_path / MEETING_FOLDER_NAME,
        wall_clock=lambda: FALLBACK_NOW_S,
        read_identity=refuse_to_open,
    )
    assert unit == f"{TRANSCRIBE_UNIT_PREFIX}{int(FALLBACK_NOW_S)}"


def test_a_folder_made_in_the_place_of_a_deleted_one_gets_a_job_unit_name_of_its_own(tmp_path: Path) -> None:
    # ext4 and XFS give a deleted folder's inode number to the next new one at once: recording A's folder deleted
    # during a call, and B's made, must not leave B's jobs refused as A's.
    deleted_folder = make_meeting_folder(tmp_path)
    deleted_folder_inode = deleted_folder.stat().st_ino
    deleted_folder_unit = job_unit_name(TRANSCRIBE_UNIT_PREFIX, deleted_folder)
    deleted_folder.rmdir()
    new_folder = make_meeting_folder(tmp_path, "2026-11-26_1100_budget-review")
    if new_folder.stat().st_ino != deleted_folder_inode:
        pytest.skip("this filesystem did not give the deleted folder's inode number to the new one")
    # overlayfs (CI's containers) gives the inode number again, but tells no generation to tell the folders apart.
    if read_folder_identity(new_folder).generation is None:
        pytest.skip("this filesystem tells no inode generation")
    assert job_unit_name(TRANSCRIBE_UNIT_PREFIX, new_folder) != deleted_folder_unit


def test_two_folders_with_one_inode_number_and_two_generations_get_two_job_unit_names() -> None:
    first_identity = FolderIdentity(device=0xFD01, inode=0x72A1B30, generation=0x9502A114)
    second_identity = dataclasses.replace(first_identity, generation=0x182A3A27)
    first_unit = job_unit_name(TRANSCRIBE_UNIT_PREFIX, Path("first"), read_identity=lambda _folder: first_identity)
    second_unit = job_unit_name(TRANSCRIBE_UNIT_PREFIX, Path("second"), read_identity=lambda _folder: second_identity)
    assert first_unit == f"{TRANSCRIBE_UNIT_PREFIX}fd01-72a1b30-9502a114"
    assert second_unit == f"{TRANSCRIBE_UNIT_PREFIX}fd01-72a1b30-182a3a27"


def test_a_folder_whose_filesystem_keeps_no_generation_is_named_by_device_and_inode() -> None:
    identity = FolderIdentity(device=0x2D, inode=0x1F4, generation=None)
    unit = job_unit_name(LISTENING_COPY_UNIT_PREFIX, Path("folder"), read_identity=lambda _folder: identity)
    assert unit == f"{LISTENING_COPY_UNIT_PREFIX}2d-1f4"


@pytest.mark.parametrize("is_loaded", [True, False])
def test_a_refused_unit_runs_when_systemd_still_holds_it(is_loaded: bool) -> None:
    asked: list[str] = []

    def answer_whether_loaded(unit: str) -> bool:
        asked.append(unit)
        return is_loaded

    assert is_refused_unit_running(f"{TRANSCRIBE_UNIT_PREFIX}1", answer_whether_loaded) is is_loaded
    assert asked == [f"{TRANSCRIBE_UNIT_PREFIX}1"]


def test_a_refused_unit_that_cannot_be_looked_up_does_not_run() -> None:
    def fail_to_answer(_unit: str) -> bool:
        raise UnitError("systemctl did not answer within 15 s")

    assert is_refused_unit_running(f"{TRANSCRIBE_UNIT_PREFIX}1", fail_to_answer) is False


# The commands that ask the user manager and the system manager what they are doing, in that order.
SYSTEM_MANAGER_STATE_COMMAND = ["systemctl", "is-system-running"]
USER_MANAGER_STATE_COMMAND = ["systemctl", "--user", "is-system-running"]
# What ``systemctl is-system-running`` exits with for every state but "running".
NOT_RUNNING_EXIT_CODE = 1


def answer_manager_states(
    system_state: str | BaseException, user_state: str | BaseException, asked: list[list[str]]
) -> Callable[..., subprocess.CompletedProcess[str]]:
    """Return a stand-in for ``_run_systemctl`` that says each manager's state, or raises for it, and notes the asks."""

    def answer(arguments: Sequence[str], timeout_s: float = SYSTEMCTL_TIMEOUT_S) -> subprocess.CompletedProcess[str]:
        asked.append(list(arguments))
        state = user_state if "--user" in arguments else system_state
        if isinstance(state, BaseException):
            raise state
        exit_code = 0 if state == "running" else NOT_RUNNING_EXIT_CODE
        return subprocess.CompletedProcess(list(arguments), exit_code, stdout=f"{state}\n", stderr="")

    return answer


@pytest.mark.parametrize(
    ("system_state", "user_state"),
    [
        ("stopping", "running"),  # a power-off or reboot
        ("running", "stopping"),  # the user manager heads for exit.target: the last login ends
        ("degraded", "stopping"),
    ],
)
def test_a_stopping_system_or_user_manager_is_a_shutdown(
    monkeypatch: pytest.MonkeyPatch, system_state: str, user_state: str
) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(systemd_units, "_run_systemctl", answer_manager_states(system_state, user_state, asked))
    assert systemd_units.is_shutting_down()


@pytest.mark.parametrize("state", ["running", "degraded", "starting", "initializing", "maintenance", "offline", ""])
def test_managers_that_are_not_stopping_are_no_shutdown(monkeypatch: pytest.MonkeyPatch, state: str) -> None:
    # The exit code is non-zero for every state but "running", "degraded" included: only the printed state counts.
    asked: list[list[str]] = []
    monkeypatch.setattr(systemd_units, "_run_systemctl", answer_manager_states(state, state, asked))
    assert not systemd_units.is_shutting_down()
    assert asked == [USER_MANAGER_STATE_COMMAND, SYSTEM_MANAGER_STATE_COMMAND]


@pytest.mark.parametrize(
    "failure",
    [
        systemd_units.SystemctlMissingError("systemctl is not installed"),
        UnitError(f"systemctl did not answer within {SYSTEMCTL_TIMEOUT_S} s"),
        PermissionError(13, "Permission denied"),
    ],
)
def test_managers_that_cannot_be_asked_are_no_shutdown(monkeypatch: pytest.MonkeyPatch, failure: BaseException) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(systemd_units, "_run_systemctl", answer_manager_states(failure, failure, asked))
    assert not systemd_units.is_shutting_down()
    assert asked == [USER_MANAGER_STATE_COMMAND, SYSTEM_MANAGER_STATE_COMMAND]


def test_a_system_manager_that_cannot_be_asked_still_lets_a_stopping_user_manager_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[str]] = []
    no_answer = UnitError(f"systemctl did not answer within {SYSTEMCTL_TIMEOUT_S} s")
    monkeypatch.setattr(systemd_units, "_run_systemctl", answer_manager_states(no_answer, "stopping", asked))
    assert systemd_units.is_shutting_down()


@pytest.mark.parametrize(
    "failure",
    [FileNotFoundError(2, "No such file or directory"), subprocess.TimeoutExpired(["systemctl"], SYSTEMCTL_TIMEOUT_S)],
)
def test_a_missing_or_silent_systemctl_is_no_shutdown(monkeypatch: pytest.MonkeyPatch, failure: Exception) -> None:
    def fail(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
        raise failure

    monkeypatch.setattr(systemd_units.subprocess, "run", fail)
    assert not systemd_units.is_shutting_down()


# --- whether a stop came from a stopping manager: three answers, for a job's stop signal ------------------------------

NO_ANSWER = UnitError(f"systemctl did not answer within {SYSTEMCTL_TIMEOUT_S} s")


@pytest.mark.parametrize(
    ("user_state", "system_state", "expected_answer"),
    [
        ("stopping", "running", ManagerStopState.STOPPING),  # the last login ends
        ("stopping", NO_ANSWER, ManagerStopState.STOPPING),
        ("running", "stopping", ManagerStopState.STOPPING),  # a power-off or reboot
        (NO_ANSWER, "stopping", ManagerStopState.STOPPING),
        ("running", "running", ManagerStopState.NOT_STOPPING),  # a stop by hand
        ("degraded", "degraded", ManagerStopState.NOT_STOPPING),
        ("running", "starting", ManagerStopState.NOT_STOPPING),
        (NO_ANSWER, NO_ANSWER, ManagerStopState.CANNOT_TELL),
        # One manager unheard is enough doubt: it may be the one that stops.
        ("running", NO_ANSWER, ManagerStopState.CANNOT_TELL),
        (NO_ANSWER, "running", ManagerStopState.CANNOT_TELL),
        # A manager that prints "unknown" (or nothing) has not said what it does, nor has one that is not running.
        ("unknown", "running", ManagerStopState.CANNOT_TELL),
        ("running", "", ManagerStopState.CANNOT_TELL),
        ("offline", "running", ManagerStopState.CANNOT_TELL),
    ],
)
def test_the_managers_stop_state_has_three_answers(
    monkeypatch: pytest.MonkeyPatch,
    user_state: str | BaseException,
    system_state: str | BaseException,
    expected_answer: ManagerStopState,
) -> None:
    asked: list[list[str]] = []
    monkeypatch.setattr(systemd_units, "_run_systemctl", answer_manager_states(system_state, user_state, asked))
    assert systemd_units.read_manager_stop_state() is expected_answer


def test_a_stopping_user_manager_settles_it_without_asking_the_system_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On a power-off a job has seconds after SIGTERM; the user manager answers over its own socket, without the bus.
    asked: list[list[str]] = []
    monkeypatch.setattr(systemd_units, "_run_systemctl", answer_manager_states(NO_ANSWER, "stopping", asked))
    assert systemd_units.read_manager_stop_state() is ManagerStopState.STOPPING
    assert asked == [USER_MANAGER_STATE_COMMAND]


def test_a_shutdown_check_still_says_no_when_the_managers_cannot_tell(monkeypatch: pytest.MonkeyPatch) -> None:
    # The supervisor's question stays a yes or no: "cannot tell" starts the jobs, as it always did.
    asked: list[list[str]] = []
    monkeypatch.setattr(systemd_units, "_run_systemctl", answer_manager_states("unknown", NO_ANSWER, asked))
    assert systemd_units.read_manager_stop_state() is ManagerStopState.CANNOT_TELL
    assert not systemd_units.is_shutting_down()


def test_the_managers_are_asked_with_a_short_timeout_of_their_own(monkeypatch: pytest.MonkeyPatch) -> None:
    # The check runs between "Saved" and the jobs' start: a bus that does not answer must not hold them for 2 x 15 s.
    timeouts_s: list[float] = []

    def answer_running(arguments: list[str], **options: object) -> subprocess.CompletedProcess[str]:
        timeouts_s.append(options["timeout"])  # type: ignore[arg-type]
        return subprocess.CompletedProcess(arguments, 0, stdout="running\n", stderr="")

    monkeypatch.setattr(systemd_units.subprocess, "run", answer_running)
    assert not systemd_units.is_shutting_down()
    manager_state_timeout_s = systemd_units.MANAGER_STATE_TIMEOUT_S
    assert timeouts_s == [manager_state_timeout_s, manager_state_timeout_s]
    assert manager_state_timeout_s < SYSTEMCTL_TIMEOUT_S
