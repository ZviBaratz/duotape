"""The OBS an earlier recording left open in duotape's unit: found by its cgroup, and closed before the next start."""

from __future__ import annotations

import signal
from pathlib import Path

import pytest

from conftest import run_as_another_user
from duotape.obs_leftover import LeftoverObs, find_leftover_obs, read_process_unit

PROCESS_ID = 4242
OWN_UNIT_CGROUP = "0::/user.slice/user-1000.slice/user@1000.service/app.slice/duotape-obs.service\n"
# An OBS the user opened from the desktop's launcher runs in a scope of its own.
USER_SCOPE_CGROUP = (
    "0::/user.slice/user-1000.slice/user@1000.service/app.slice/app-gnome-com.obsproject.Studio-7.scope\n"
)
EXIT_TIMEOUT_S = 20.0
HIDDEN_EXIT_TIMEOUT_S = 5.0
WINDOW_SETTLE_S = 1.0
POLL_INTERVAL_S = 0.25


def make_proc(tmp_path: Path, processes: dict[int, tuple[str, str]]) -> Path:
    """Build a fake /proc: per process id, its name in ``comm`` and its cgroup in ``cgroup``."""
    proc_dir = tmp_path / "proc"
    for process_id, (process_name, cgroup) in processes.items():
        process_dir = proc_dir / str(process_id)
        process_dir.mkdir(parents=True)
        (process_dir / "comm").write_text(f"{process_name}\n", encoding="utf-8")
        (process_dir / "cgroup").write_text(cgroup, encoding="utf-8")
    return proc_dir


def test_a_process_unit_is_read_from_its_cgroup(tmp_path: Path) -> None:
    proc_dir = make_proc(tmp_path, {PROCESS_ID: ("obs", OWN_UNIT_CGROUP)})
    assert read_process_unit(PROCESS_ID, proc_dir) == "duotape-obs.service"
    assert read_process_unit(PROCESS_ID + 1, proc_dir) is None  # it has exited


def test_only_the_obs_in_duotapes_unit_is_left_over(tmp_path: Path) -> None:
    proc_dir = make_proc(
        tmp_path,
        {
            100: ("obs", OWN_UNIT_CGROUP),
            200: ("obs", USER_SCOPE_CGROUP),  # the user's own OBS is never touched
            300: ("obs-browser-pa", OWN_UNIT_CGROUP),  # OBS's helper processes end with OBS
        },
    )
    (proc_dir / "self").mkdir()
    assert find_leftover_obs(proc_dir=proc_dir) == [100]


class FakeLeftoverWorld:
    """A leftover OBS, its tray item and systemd's view of its unit, on a fake clock.

    By default OBS closes on SIGINT with its window hidden, as one whose control script prepared that window does.
    """

    def __init__(
        self, *, exits_on_sigint: bool = True, can_show_window: bool = True, closes_while_hidden: bool = True
    ) -> None:
        self.now_s = 0.0
        self.events: list[str] = []
        self.running_process_ids = {PROCESS_ID}
        self.exits_on_sigint = exits_on_sigint
        self.can_show_window = can_show_window
        # False plays an OBS whose hidden window was not prepared: it ignores SIGINT until its window is shown.
        self.closes_while_hidden = closes_while_hidden
        self.is_window_shown = False
        self.shown_at_s: list[float] = []

    def clock(self) -> float:
        return self.now_s

    def sleep(self, seconds: float) -> None:
        if seconds == WINDOW_SETTLE_S:
            self.events.append("settle")
        self.now_s += seconds

    def find(self) -> list[int]:
        return sorted(self.running_process_ids)

    def show_window(self, process_id: int) -> bool:
        self.events.append(f"show:{process_id}")
        self.shown_at_s.append(self.now_s)
        self.is_window_shown = self.can_show_window
        return self.can_show_window

    def send_signal(self, process_id: int, signal_number: int) -> None:
        self.events.append(f"signal:{process_id}:{signal.Signals(signal_number).name}")
        if self.exits_on_sigint and (self.closes_while_hidden or self.is_window_shown):
            self.running_process_ids.discard(process_id)

    def is_unit_loaded(self) -> bool:
        # systemd unloads the unit (it was started with --collect) once nothing runs in it.
        return bool(self.running_process_ids)

    def closer(self) -> LeftoverObs:
        return LeftoverObs(
            clock=self.clock,
            sleep=self.sleep,
            exit_timeout_s=EXIT_TIMEOUT_S,
            hidden_exit_timeout_s=HIDDEN_EXIT_TIMEOUT_S,
            window_settle_s=WINDOW_SETTLE_S,
            poll_interval_s=POLL_INTERVAL_S,
            find_process_ids=self.find,
            show_window=self.show_window,
            send_signal=self.send_signal,
            is_unit_loaded=self.is_unit_loaded,
        )


def test_no_leftover_needs_nothing() -> None:
    world = FakeLeftoverWorld()
    world.running_process_ids.clear()
    assert world.closer().close() is True
    assert world.events == []


def test_a_leftover_is_sent_sigint_first_and_closes_with_its_window_hidden() -> None:
    # Its control script's report may be stale, so SIGINT is tried first whatever it says: an OBS whose hidden window
    # the script prepared closes at once, and nothing is shown.
    world = FakeLeftoverWorld()
    assert world.closer().close() is True
    assert world.events == [f"signal:{PROCESS_ID}:SIGINT"]


def test_a_hidden_leftover_that_ignores_sigint_is_shown_then_closed_like_its_close_button() -> None:
    # A shown OBS answers SIGINT as it answers its close button.
    world = FakeLeftoverWorld(closes_while_hidden=False)
    assert world.closer().close() is True
    assert world.events == [
        f"signal:{PROCESS_ID}:SIGINT",
        f"show:{PROCESS_ID}",
        "settle",
        f"signal:{PROCESS_ID}:SIGINT",
    ]
    assert world.shown_at_s[0] >= HIDDEN_EXIT_TIMEOUT_S


def test_a_leftover_that_does_not_exit_is_reported_and_never_killed() -> None:
    world = FakeLeftoverWorld(exits_on_sigint=False, can_show_window=False)
    assert world.closer().close() is False
    sigint_event = f"signal:{PROCESS_ID}:SIGINT"
    assert [event for event in world.events if event.startswith("signal:")] == [sigint_event, sigint_event]
    # The wait for its exit runs from the first signal, so the start waits no longer than before.
    assert EXIT_TIMEOUT_S <= world.now_s <= EXIT_TIMEOUT_S + POLL_INTERVAL_S


def test_a_leftover_that_exits_before_the_signal_counts_as_closed() -> None:
    world = FakeLeftoverWorld()

    def exited_already(process_id: int, _signal_number: int) -> None:
        world.running_process_ids.discard(process_id)
        raise ProcessLookupError(process_id)

    world.send_signal = exited_already
    assert world.closer().close() is True


def test_closing_waits_until_systemd_has_unloaded_the_unit() -> None:
    # A new OBS unit cannot take the name while the old one is still loaded.
    world = FakeLeftoverWorld()
    unloaded_at_s = 3.0
    world.is_unit_loaded = lambda: world.now_s < unloaded_at_s
    assert world.closer().close() is True
    assert world.now_s >= unloaded_at_s


def test_a_unit_that_stays_loaded_is_reported() -> None:
    world = FakeLeftoverWorld()
    world.is_unit_loaded = lambda: True
    assert world.closer().close() is False


def test_an_obs_still_running_is_not_closed_whatever_systemd_says() -> None:
    world = FakeLeftoverWorld(exits_on_sigint=False)
    world.is_unit_loaded = lambda: False
    assert world.closer().close() is False


def test_another_users_duotape_obs_is_not_left_over(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Their own duotape runs OBS in a unit of the same name, under their own user manager.
    proc_dir = make_proc(tmp_path, {100: ("obs", OWN_UNIT_CGROUP)})
    run_as_another_user(monkeypatch)
    assert find_leftover_obs(proc_dir=proc_dir) == []


def test_a_process_that_cannot_be_signalled_is_skipped() -> None:
    # A process ID reused by another user's process between the search and the signal.
    world = FakeLeftoverWorld()

    def refuse(process_id: int, _signal_number: int) -> None:
        world.running_process_ids.discard(process_id)
        raise PermissionError(1, "Operation not permitted")

    world.send_signal = refuse
    assert world.closer().close() is True
