"""Run one supervisor in its own process, so ``test_session_signals.py`` can send it real stop signals.

Usage: ``signal_session_child.py SCENARIO WORK_DIR``. It prints the session's final phase and exits with the
supervisor's exit code, or with ``PROBLEMS_EXIT_CODE`` when the session ended with problems (printed to stderr).
Everything but the GLib main loop and the signals is a fake, so no desktop is needed.
"""

from __future__ import annotations

import os
import signal
import sys
from pathlib import Path

import gi

gi.require_version("GLib", "2.0")
from gi.repository import GLib  # noqa: E402  (the version must be required first)

from conftest import load_fixture_objects  # noqa: E402
from duotape import session as session_module  # noqa: E402
from duotape.config import Settings  # noqa: E402
from duotape.pipewire_graph import parse_pw_dump  # noqa: E402
from duotape.runtime_paths import RuntimePaths  # noqa: E402
from duotape.session import SessionSupervisor, sleep_serving_events  # noqa: E402
from duotape.session_dependencies import SessionRequest  # noqa: E402
from duotape.session_state import read_status  # noqa: E402
from fakes import make_dependencies  # noqa: E402

SIGNAL_BEFORE_LOOP = "signal-before-loop"
SECOND_SIGNAL_DURING_SAVE = "second-signal-during-save"
STOP_SIGNAL_DURING_HEALTH_CHECK = "stop-signal-during-health-check"
PROBLEMS_EXIT_CODE = 3
FIRST_SIGNAL_DELAY_MS = 50
RECORDER_EXIT_DELAY_S = 1.0


def send_stop_signal() -> None:
    os.kill(os.getpid(), signal.SIGINT)


def send_signal_just_before_the_sources_are_installed() -> None:
    """Make the stop signal land after ``run()`` checked for one, and before GLib listens for the next."""
    install_signal_source = session_module.add_unix_signal_source
    has_sent_signal = False

    def install_after_a_signal(*arguments: object) -> int:
        nonlocal has_sent_signal
        if not has_sent_signal:
            has_sent_signal = True
            send_stop_signal()
        return install_signal_source(*arguments)

    session_module.add_unix_signal_source = install_after_a_signal


def send_a_second_signal_during_the_save(dependencies: object) -> None:
    """Stop the session from inside its main loop, then send a second stop signal while it waits for the recorder.

    The first signal's timer is armed only once the main loop installs its signal sources. Armed before ``run()``, it
    could fire while the start's settle sleep serves GLib's events, on a slow machine: a stop during the start, which
    cancels the session instead of testing the save.
    """
    fake_sleep = dependencies.sleep  # type: ignore[attr-defined]
    install_signal_source = session_module.add_unix_signal_source
    has_armed_first_signal = False
    has_sent_first_signal = False
    has_sent_second_signal = False

    def send_first_signal() -> bool:
        nonlocal has_sent_first_signal
        has_sent_first_signal = True
        send_stop_signal()
        return GLib.SOURCE_REMOVE

    def sleep_after_a_second_signal(seconds: float) -> None:
        nonlocal has_sent_second_signal
        # The start sleeps too, while ffmpeg settles; a signal then would be a stop during the start, not the save.
        if has_sent_first_signal and not has_sent_second_signal:
            has_sent_second_signal = True
            send_stop_signal()
        main_context = GLib.MainContext.default()
        while main_context.pending():
            main_context.iteration(False)
        fake_sleep(seconds)

    def arm_the_first_signal_as_the_main_loop_listens(*arguments: object) -> int:
        nonlocal has_armed_first_signal
        if not has_armed_first_signal:
            has_armed_first_signal = True
            GLib.timeout_add(FIRST_SIGNAL_DELAY_MS, send_first_signal)
        return install_signal_source(*arguments)

    session_module.add_unix_signal_source = arm_the_first_signal_as_the_main_loop_listens
    dependencies.sleep = sleep_after_a_second_signal  # type: ignore[attr-defined]


def send_the_stop_signal_during_a_health_check(supervisor: SessionSupervisor, dependencies: object) -> None:
    """Run a health check during which the unit's stop signal lands, and ffmpeg exits on it.

    The signal lands while the check reads the audio graph, which is its slow part and so where a real signal is
    most likely to find it. GLib cannot hand the signal to the supervisor before the check returns.
    """
    read_graph = dependencies.read_graph  # type: ignore[attr-defined]

    def read_graph_while_the_signal_lands() -> object:
        dependencies.recorders[0].alive = False  # type: ignore[attr-defined]
        send_stop_signal()
        return read_graph()

    def run_a_health_check_as_the_signal_lands() -> bool:
        dependencies.read_graph = read_graph_while_the_signal_lands  # type: ignore[attr-defined]
        # From here on the supervisor sleeps as in production: by serving the pending GLib events.
        dependencies.sleep = sleep_serving_events  # type: ignore[attr-defined]
        supervisor.check_health()
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(FIRST_SIGNAL_DELAY_MS, run_a_health_check_as_the_signal_lands)


def main(scenario: str, work_dir: Path) -> int:
    paths = RuntimePaths(work_dir / "runtime")
    paths.obs_dir.mkdir(parents=True)
    settings = Settings(recordings_dir=work_dir / "Recordings")
    settings.recordings_dir.mkdir()
    graph = parse_pw_dump(load_fixture_objects("pw_dump_laptop.json"))
    dependencies = make_dependencies(
        [],
        graph,
        settings.recordings_dir / "obs.mp4",
        recorder_exit_delay_s=RECORDER_EXIT_DELAY_S,
    )
    request = SessionRequest(mode="audio", language="en", title="signals", transcribe=False)
    supervisor = SessionSupervisor(request, settings, paths, dependencies)
    if scenario == SIGNAL_BEFORE_LOOP:
        send_signal_just_before_the_sources_are_installed()
    elif scenario == SECOND_SIGNAL_DURING_SAVE:
        send_a_second_signal_during_the_save(dependencies)
    elif scenario == STOP_SIGNAL_DURING_HEALTH_CHECK:
        send_the_stop_signal_during_a_health_check(supervisor, dependencies)
    else:
        raise SystemExit(f"unknown scenario: {scenario}")
    exit_code = supervisor.run()
    status = read_status(paths.status_file)
    print(status.phase if status else "no status")
    if status is not None and status.warnings:
        print("\n".join(status.warnings), file=sys.stderr)
        return PROBLEMS_EXIT_CODE
    return exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1], Path(sys.argv[2])))
