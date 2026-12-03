from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from duotape import systemd_units
from duotape.systemd_units import (
    LISTENING_COPY_UNIT_PREFIX,
    OBS_UNIT,
    SESSION_STOP_TIMEOUT_S,
    SESSION_UNIT,
    SYSTEMCTL_TIMEOUT_S,
    TRANSCRIBE_UNIT_PREFIX,
    TRAY_UNIT,
    UnitError,
    build_systemd_run_command,
    session_properties,
    start_transient_unit,
    stop_unit_command,
    tray_unit_properties,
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


def test_parse_main_pid() -> None:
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
