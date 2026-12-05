"""The transcription turn: one transcript is made at a time, whichever transcription unit makes it."""

from __future__ import annotations

import fcntl
import os
import signal
import stat
import threading
from pathlib import Path
from typing import NoReturn

import pytest

from duotape.runtime_paths import RuntimePaths
from duotape.transcription_turn import hold_transcription_turn

# How long a second holder is given to (wrongly) take a turn that is held; it must still be waiting after it.
HELD_TURN_GRACE_S = 0.2
# How long a second holder may take to get the turn once it is let go, or a stop signal to end a wait. Only reached
# when the code is broken; the tests then fail instead of hanging.
HANDOVER_LIMIT_S = 5.0
TERMINATED_EXIT_CODE = 128 + signal.SIGTERM


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    root = tmp_path / "duotape"
    root.mkdir(mode=0o700)
    return RuntimePaths(root)


def is_turn_free(paths: RuntimePaths) -> bool:
    """Return whether the turn can be taken now, without waiting: a lock on a descriptor of its own."""
    with paths.transcription_turn_lock_file.open("a") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        fcntl.flock(lock_file, fcntl.LOCK_UN)
    return True


def test_the_turn_is_held_for_the_block_and_let_go_after_it(paths: RuntimePaths) -> None:
    with hold_transcription_turn(paths):
        assert not is_turn_free(paths)
    assert is_turn_free(paths)


def test_the_lock_file_is_owner_only_in_the_runtime_folder(paths: RuntimePaths) -> None:
    with hold_transcription_turn(paths):
        pass
    assert paths.transcription_turn_lock_file.parent == paths.root
    assert stat.S_IMODE(paths.transcription_turn_lock_file.stat().st_mode) == 0o600


@pytest.mark.parametrize("ending", [SystemExit(TERMINATED_EXIT_CODE), RuntimeError("whisper crashed")])
def test_the_turn_is_let_go_when_the_block_raises(paths: RuntimePaths, ending: BaseException) -> None:
    with pytest.raises(type(ending)), hold_transcription_turn(paths):
        raise ending
    assert is_turn_free(paths)


def test_a_second_holder_waits_until_the_first_lets_go(paths: RuntimePaths) -> None:
    second_holds_the_turn = threading.Event()

    def take_the_second_turn() -> None:
        with hold_transcription_turn(paths):
            second_holds_the_turn.set()

    # A daemon, so a broken lock that never lets go cannot keep the test run from ending.
    second_holder = threading.Thread(target=take_the_second_turn, daemon=True)
    with hold_transcription_turn(paths):
        second_holder.start()
        assert not second_holds_the_turn.wait(HELD_TURN_GRACE_S)
    assert second_holds_the_turn.wait(HANDOVER_LIMIT_S)
    second_holder.join(HANDOVER_LIMIT_S)


def raise_terminated(_signal_number: int, _frame: object) -> NoReturn:
    """Turn SIGTERM into SystemExit, as the transcription unit does (``cli._stop_signal_exits``)."""
    raise SystemExit(TERMINATED_EXIT_CODE)


def test_a_stop_signal_ends_the_wait_for_the_turn(paths: RuntimePaths) -> None:
    # A logout or a power-off stops a unit that waits for the turn; it must end then, not when systemd kills it.
    main_thread_id = threading.main_thread().ident
    assert main_thread_id is not None
    previous_handler = signal.signal(signal.SIGTERM, raise_terminated)
    with paths.transcription_turn_lock_file.open("a") as held_elsewhere:
        fcntl.flock(held_elsewhere, fcntl.LOCK_EX)
        stop_timer = threading.Timer(HELD_TURN_GRACE_S, signal.pthread_kill, (main_thread_id, signal.SIGTERM))
        # If the signal did not end the wait, the turn is let go later, so the test fails instead of hanging.
        release_timer = threading.Timer(HANDOVER_LIMIT_S, fcntl.flock, (held_elsewhere, fcntl.LOCK_UN))
        stop_timer.start()
        release_timer.start()
        try:
            with pytest.raises(SystemExit) as stop, hold_transcription_turn(paths):
                pass
        finally:
            stop_timer.cancel()
            release_timer.cancel()
            signal.signal(signal.SIGTERM, previous_handler)
    assert stop.value.code == TERMINATED_EXIT_CODE
    assert is_turn_free(paths)


def test_a_turn_that_cannot_be_taken_lets_the_transcription_run(
    paths: RuntimePaths, caplog: pytest.LogCaptureFixture
) -> None:
    # The turn protects transcripts; a runtime folder where it cannot be taken must not cost the transcript.
    paths.transcription_turn_lock_file.symlink_to(paths.root / "elsewhere.lock")
    ran = False
    with hold_transcription_turn(paths):
        ran = True
    assert ran
    assert not (paths.root / "elsewhere.lock").exists()
    assert "transcription turn" in caplog.text


def test_the_turn_is_not_inherited_by_the_programs_the_transcription_runs(paths: RuntimePaths) -> None:
    # whisper-cli and ffmpeg run as children; a child that outlived the job must not keep the turn.
    lock_file_path = os.path.realpath(paths.transcription_turn_lock_file)
    with hold_transcription_turn(paths):
        lock_descriptors = [
            int(entry.name) for entry in Path("/proc/self/fd").iterdir() if os.path.realpath(entry) == lock_file_path
        ]
        assert lock_descriptors
        assert not any(os.get_inheritable(descriptor) for descriptor in lock_descriptors)
