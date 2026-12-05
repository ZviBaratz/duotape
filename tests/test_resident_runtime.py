"""The resident's runtime: the pieces that are plain Python (the main loop itself is not run here)."""

from __future__ import annotations

import gc
import logging
import os
import subprocess
import weakref
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from duotape.resident_runtime import (
    NEXT_EXPORT_NUMBER_VARIABLE,
    PACKAGE_FILE_MISSING_FINGERPRINT,
    RE_EXECUTE_COMMAND,
    START_CHILD_WAIT_S,
    QuitCoordinator,
    make_call_later,
    make_installation_fingerprint_reader,
    make_re_execute,
    make_start_catch_up,
    make_start_recording,
    make_watched_spawn,
    start_command,
    take_first_export_number,
)
from duotape.systemd_units import CATCH_UP_RUNTIME_LIMIT_S, CATCH_UP_UNIT

# How long the test with this system's GLib waits for ``true`` to end before it fails.
REAL_CHILD_WAIT_LIMIT_S = 10


class FakeTimers:
    """Stands in for ``GLib.timeout_add``: records the delay in milliseconds and the function it would call."""

    def __init__(self) -> None:
        self.scheduled: list[tuple[int, Callable[[], bool]]] = []

    def __call__(self, delay_ms: int, function: Callable[[], bool]) -> int:
        self.scheduled.append((delay_ms, function))
        return len(self.scheduled)


def make_coordinator() -> tuple[QuitCoordinator, FakeTimers, list[int]]:
    timers = FakeTimers()
    stops: list[int] = []
    coordinator = QuitCoordinator(stop_main_loop=lambda: stops.append(1), call_later=make_call_later(timers))
    return coordinator, timers, stops


def test_call_later_runs_the_callback_once_and_asks_glib_to_drop_the_source() -> None:
    timers = FakeTimers()
    calls: list[str] = []
    make_call_later(timers)(1.5, lambda: calls.append("ran"))
    delay_ms, wrapper = timers.scheduled[0]
    assert delay_ms == 1500
    assert wrapper() is False
    assert calls == ["ran"]


def test_fingerprint_is_the_inode_and_modification_time(tmp_path: Path) -> None:
    package_file = tmp_path / "__init__.py"
    package_file.write_text("")
    launcher = tmp_path / "duotape"
    launcher.write_text("")
    read = make_installation_fingerprint_reader(package_file, launcher)
    stat = package_file.stat()
    assert read() == (stat.st_ino, stat.st_mtime_ns)


def test_fingerprint_changes_when_the_package_is_replaced(tmp_path: Path) -> None:
    package_file = tmp_path / "__init__.py"
    package_file.write_text("old")
    launcher = tmp_path / "duotape"
    launcher.write_text("")
    read = make_installation_fingerprint_reader(package_file, launcher)
    before = read()
    replacement = tmp_path / "new"
    replacement.write_text("new")
    os.replace(replacement, package_file)
    assert read() != before


def test_fingerprint_is_none_when_the_launcher_is_gone(tmp_path: Path) -> None:
    package_file = tmp_path / "__init__.py"
    package_file.write_text("")
    read = make_installation_fingerprint_reader(package_file, tmp_path / "no-launcher")
    assert read() is None


def test_a_missing_package_file_with_the_launcher_present_is_a_change_not_an_uninstall(tmp_path: Path) -> None:
    # An upgrade that moves the package but keeps the launcher: the resident must re-execute, not say "uninstalled".
    launcher = tmp_path / "duotape"
    launcher.write_text("")
    read = make_installation_fingerprint_reader(tmp_path / "gone" / "__init__.py", launcher)
    assert read() == PACKAGE_FILE_MISSING_FINGERPRINT


def make_stat_fail(monkeypatch: pytest.MonkeyPatch, failing_path: Path) -> None:
    """Make ``Path.stat`` raise ``PermissionError`` for ``failing_path`` only (root-safe, unlike ``chmod 0``)."""
    real_stat = Path.stat

    def stat(self: Path, *args: object, **kwargs: object) -> os.stat_result:
        if self == failing_path:
            raise PermissionError("denied")
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", stat)


def test_fingerprint_keeps_the_last_one_when_the_stat_fails_for_another_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_file = tmp_path / "__init__.py"
    package_file.write_text("")
    launcher = tmp_path / "duotape"
    launcher.write_text("")
    read = make_installation_fingerprint_reader(package_file, launcher)
    first = read()
    assert first != PACKAGE_FILE_MISSING_FINGERPRINT
    make_stat_fail(monkeypatch, package_file)
    assert read() == first


def test_a_stat_error_before_the_first_good_read_is_not_an_uninstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package_file = tmp_path / "__init__.py"
    package_file.write_text("")
    launcher = tmp_path / "duotape"
    launcher.write_text("")
    make_stat_fail(monkeypatch, package_file)
    read = make_installation_fingerprint_reader(package_file, launcher)
    assert read() == PACKAGE_FILE_MISSING_FINGERPRINT


def test_the_missing_package_fingerprint_never_equals_a_real_one(tmp_path: Path) -> None:
    package_file = tmp_path / "__init__.py"
    package_file.write_text("")
    launcher = tmp_path / "duotape"
    launcher.write_text("")
    assert make_installation_fingerprint_reader(package_file, launcher)() != PACKAGE_FILE_MISSING_FINGERPRINT


def test_quit_gives_the_exit_code_asked_for() -> None:
    coordinator, _timers, _stops = make_coordinator()
    coordinator.quit(3)
    assert coordinator.exit_code == 3


def test_re_execute_reads_the_number_at_exec_time_and_sets_it_before_the_exec() -> None:
    environment: dict[str, str] = {}
    next_number = [2]
    seen_by_execv: list[tuple[str, dict[str, str]]] = []

    def execv(path: Path, argv: list[str]) -> None:
        # What the new image would inherit: a copy of the environment at the moment of the exec.
        seen_by_execv.append((str(path), dict(environment)))
        assert argv == [str(path), RE_EXECUTE_COMMAND]

    re_execute = make_re_execute(Path("/usr/bin/duotape"), lambda: next_number[0], environment, execv)
    next_number[0] = 5  # the tray exported again after the factory was built
    re_execute()
    assert seen_by_execv == [("/usr/bin/duotape", {NEXT_EXPORT_NUMBER_VARIABLE: "5"})]
    assert RE_EXECUTE_COMMAND == "_tray"


def test_re_execute_drops_the_variable_and_returns_when_the_exec_fails() -> None:
    environment: dict[str, str] = {"OTHER": "kept"}

    def failing_execv(_path: object, _argv: list[str]) -> None:
        raise OSError("no such launcher")

    make_re_execute(Path("/usr/bin/duotape"), lambda: 5, environment, failing_execv)()
    assert environment == {"OTHER": "kept"}


def test_quit_with_no_start_child_stops_the_loop_at_once() -> None:
    coordinator, timers, stops = make_coordinator()
    coordinator.quit(0)
    assert stops == [1]
    assert coordinator.exit_code == 0
    assert timers.scheduled == []


def test_quit_waits_for_a_start_child_and_stops_when_it_exits() -> None:
    coordinator, timers, stops = make_coordinator()
    coordinator.child_started()
    coordinator.quit(0)
    assert stops == []
    assert timers.scheduled[0][0] == START_CHILD_WAIT_S * 1000
    coordinator.child_exited()
    assert stops == [1]


def test_quit_waits_for_every_start_child() -> None:
    coordinator, _timers, stops = make_coordinator()
    coordinator.child_started()
    coordinator.child_started()
    coordinator.quit(0)
    coordinator.child_exited()
    assert stops == []
    coordinator.child_exited()
    assert stops == [1]


def test_a_child_still_running_after_the_wait_is_not_waited_for() -> None:
    coordinator, timers, stops = make_coordinator()
    coordinator.child_started()
    coordinator.quit(0)
    assert timers.scheduled[0][1]() is False
    assert stops == [1]


def test_the_loop_is_stopped_once_however_the_ends_arrive() -> None:
    coordinator, timers, stops = make_coordinator()
    coordinator.child_started()
    coordinator.quit(0)
    coordinator.child_exited()
    timers.scheduled[0][1]()
    coordinator.quit(0)
    coordinator.stop_now(0)
    assert stops == [1]


def test_a_child_exiting_without_a_quit_stops_nothing() -> None:
    coordinator, _timers, stops = make_coordinator()
    coordinator.child_started()
    coordinator.child_exited()
    assert stops == []
    assert coordinator.has_finished is False


def test_the_first_exit_code_is_kept() -> None:
    coordinator, _timers, _stops = make_coordinator()
    coordinator.child_started()
    coordinator.quit(0)
    coordinator.quit(3)
    assert coordinator.exit_code == 0


def test_a_stop_signal_does_not_wait_for_children() -> None:
    coordinator, _timers, stops = make_coordinator()
    coordinator.child_started()
    coordinator.stop_now(0)
    assert stops == [1]
    assert coordinator.has_finished is True


def test_a_quit_after_a_signal_changes_nothing() -> None:
    coordinator, _timers, stops = make_coordinator()
    coordinator.stop_now(0)
    coordinator.quit(5)
    assert coordinator.exit_code == 0
    assert stops == [1]


def test_the_first_export_number_is_one_without_the_variable() -> None:
    environment: dict[str, str] = {}
    assert take_first_export_number(environment) == 1


def test_the_export_number_handed_over_is_taken_and_removed() -> None:
    environment = {NEXT_EXPORT_NUMBER_VARIABLE: "4", "OTHER": "kept"}
    assert take_first_export_number(environment) == 4
    assert environment == {"OTHER": "kept"}


def test_a_garbled_export_number_is_dropped_and_numbering_starts_at_one() -> None:
    for garbled in ("", "x", "0", "-2"):
        environment = {NEXT_EXPORT_NUMBER_VARIABLE: garbled}
        assert take_first_export_number(environment) == 1
        assert NEXT_EXPORT_NUMBER_VARIABLE not in environment


def test_start_command_names_the_mode_explicitly() -> None:
    launcher = Path("/usr/bin/duotape")
    assert start_command(launcher, "audio") == ["/usr/bin/duotape", "start", "--audio-only"]
    assert start_command(launcher, "video") == ["/usr/bin/duotape", "start", "--video"]


class FakeGLib:
    """Stands in for ``GLib``: captures the child watches."""

    PRIORITY_DEFAULT = 0

    def __init__(self) -> None:
        self.watches: list[tuple[int, Callable[[int, int], None]]] = []

    def child_watch_add(self, _priority: int, pid: int, callback: Callable[[int, int], None]) -> int:
        self.watches.append((pid, callback))
        return len(self.watches)


class FakeChild:
    """Stands in for a running ``subprocess.Popen``."""

    def __init__(self, pid: int) -> None:
        self.pid = pid
        self.returncode: int | None = None


class StartedRecordings:
    """A fake ``Popen`` that records each command and keeps only weak references to its children."""

    def __init__(self) -> None:
        self.commands: list[list[str]] = []
        self.children: list[weakref.ref[FakeChild]] = []
        self.keywords: list[dict[str, Any]] = []

    def __call__(self, command: list[str], **keywords: Any) -> FakeChild:
        self.commands.append(command)
        self.keywords.append(keywords)
        child = FakeChild(pid=1000 + len(self.commands))
        self.children.append(weakref.ref(child))
        return child


def make_start_recording_for_test(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Callable[[str], None], FakeGLib, StartedRecordings, QuitCoordinator, list[int]]:
    started = StartedRecordings()
    monkeypatch.setattr("duotape.resident_runtime.subprocess.Popen", started)
    glib = FakeGLib()
    coordinator, _timers, stops = make_coordinator()
    return make_start_recording(Path("/usr/bin/duotape"), coordinator, glib), glib, started, coordinator, stops


def test_start_recording_runs_the_launcher_with_the_mode_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    start_recording, glib, started, _coordinator, _stops = make_start_recording_for_test(monkeypatch)
    start_recording("audio")
    start_recording("video")
    assert started.commands == [
        ["/usr/bin/duotape", "start", "--audio-only"],
        ["/usr/bin/duotape", "start", "--video"],
    ]
    assert [pid for pid, _callback in glib.watches] == [1001, 1002]


def test_a_quit_waits_for_a_started_recording_until_its_watch_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    start_recording, glib, _started, coordinator, stops = make_start_recording_for_test(monkeypatch)
    start_recording("audio")
    coordinator.quit(0)
    assert stops == []
    pid, on_exit = glib.watches[0]
    on_exit(pid, 0)
    assert stops == [1]


def test_a_started_recording_stays_referenced_until_its_watch_fires(monkeypatch: pytest.MonkeyPatch) -> None:
    start_recording, glib, started, _coordinator, _stops = make_start_recording_for_test(monkeypatch)
    start_recording("audio")
    gc.collect()
    assert started.children[0]() is not None
    pid, on_exit = glib.watches[0]
    on_exit(pid, 0)
    gc.collect()
    assert started.children[0]() is None


def test_a_wait_status_nobody_could_read_still_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    # GLib passes -1 when someone else reaped the child; the quit must not wait out the 30 s for that.
    start_recording, glib, _started, coordinator, stops = make_start_recording_for_test(monkeypatch)
    start_recording("audio")
    coordinator.quit(0)
    pid, on_exit = glib.watches[0]
    on_exit(pid, -1)
    assert stops == [1]


def test_the_exit_code_of_a_started_recording_is_kept_on_its_popen(monkeypatch: pytest.MonkeyPatch) -> None:
    start_recording, glib, started, _coordinator, _stops = make_start_recording_for_test(monkeypatch)
    start_recording("audio")
    child = started.children[0]()
    assert child is not None
    pid, on_exit = glib.watches[0]
    on_exit(pid, 3 << 8)  # exited with status 3
    assert child.returncode == 3


# --- the catch-up of missed work -----------------------------------------------------------------------------------


def make_start_catch_up_for_test(
    monkeypatch: pytest.MonkeyPatch, environment: dict[str, str] | None = None
) -> tuple[Callable[[], None], FakeGLib, StartedRecordings, QuitCoordinator, list[int]]:
    started = StartedRecordings()
    monkeypatch.setattr("duotape.resident_runtime.subprocess.Popen", started)
    glib = FakeGLib()
    coordinator, _timers, stops = make_coordinator()
    start_catch_up = make_start_catch_up(Path("/usr/bin/duotape"), coordinator, glib, environment or {})
    return start_catch_up, glib, started, coordinator, stops


def test_the_catch_up_is_started_in_its_unit_through_systemd_run(monkeypatch: pytest.MonkeyPatch) -> None:
    start_catch_up, glib, started, _coordinator, _stops = make_start_catch_up_for_test(
        monkeypatch, {"WAYLAND_DISPLAY": "wayland-0", "HOME": "/home/user"}
    )
    start_catch_up()
    (command,) = started.commands
    assert command[:3] == ["systemd-run", "--user", f"--unit={CATCH_UP_UNIT}"]
    assert command[-3:] == ["--", "/usr/bin/duotape", "_catch-up"]
    assert f"RuntimeMaxSec={CATCH_UP_RUNTIME_LIMIT_S}" in command
    assert "--setenv=WAYLAND_DISPLAY=wayland-0" in command
    assert started.keywords[0].get("stdin") == subprocess.DEVNULL
    assert [pid for pid, _callback in glib.watches] == [1001]


def test_a_quit_waits_for_the_catch_up_to_be_handed_to_systemd(monkeypatch: pytest.MonkeyPatch) -> None:
    # systemd-run runs in the resident's unit, which ends with the resident: a quit at once would kill it.
    start_catch_up, glib, _started, coordinator, stops = make_start_catch_up_for_test(monkeypatch)
    start_catch_up()
    coordinator.quit(0)
    assert stops == []
    pid, on_exit = glib.watches[0]
    on_exit(pid, 1 << 8)  # refused: a catch-up runs already
    assert stops == [1]


def test_a_catch_up_whose_systemd_run_cannot_run_is_logged_and_counts_nothing(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def fail_to_run(_command: list[str], **_keywords: Any) -> FakeChild:
        raise FileNotFoundError(2, "No such file or directory", "systemd-run")

    monkeypatch.setattr("duotape.resident_runtime.subprocess.Popen", fail_to_run)
    glib = FakeGLib()
    coordinator, _timers, stops = make_coordinator()
    with caplog.at_level(logging.ERROR):
        make_start_catch_up(Path("/usr/bin/duotape"), coordinator, glib, {})()
    assert glib.watches == []
    coordinator.quit(0)
    assert stops == [1]
    assert "could not run the catch-up command" in caplog.text


def test_this_systems_glib_reaps_a_watched_child_and_ends_the_quit_that_waits_for_it() -> None:
    glib_module = pytest.importorskip("gi.repository.GLib")
    main_loop = glib_module.MainLoop()
    # Every timer this test adds to GLib's default loop, removed at the end so none outlives it.
    timer_source_ids: list[int] = []

    def add_timer(interval_ms: int, callback: Callable[[], bool]) -> int:
        source_id = glib_module.timeout_add(interval_ms, callback)
        timer_source_ids.append(source_id)
        return source_id

    coordinator = QuitCoordinator(main_loop.quit, make_call_later(add_timer))
    spawn = make_watched_spawn(coordinator, glib_module)
    spawn(["true"], "test")
    coordinator.quit(0)
    timed_out: list[bool] = []

    def give_up() -> bool:
        timed_out.append(True)
        main_loop.quit()
        return False

    timer_source_ids.append(glib_module.timeout_add_seconds(REAL_CHILD_WAIT_LIMIT_S, give_up))
    main_loop.run()
    default_context = glib_module.MainContext.default()
    for source_id in timer_source_ids:
        # A timer that fired is gone already; removing it again would make GLib warn.
        timer_source = default_context.find_source_by_id(source_id)
        if timer_source is not None:
            timer_source.destroy()
    assert timed_out == [] and coordinator.has_finished
    assert all(default_context.find_source_by_id(source_id) is None for source_id in timer_source_ids)
