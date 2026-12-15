"""The listening-copy unit's command: the copy, its failures, its mark, and "Saved" shown again with buttons."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

from duotape import listening_copy
from duotape.button_notice import ButtonNotice, NoticeButton
from duotape.cli import main
from duotape.due_work import DueKind
from duotape.listening_copy import ListeningCopyError
from duotape.listening_copy_job import ListeningCopyJob, launch_listening_copy_unit
from duotape.notifications import Urgency
from duotape.package_data import ICON_APP, ICON_WARNING
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import ManagerStopState
from fakes import FAKE_LAUNCHER as LAUNCHER
from test_cli import (
    MANAGER_ANSWERS_AND_MARK_KEPT,
    MARK_FAILURES,
    SAVED_BODY,
    SAVED_NOTIFICATION_ID,
    FakeSystem,
    attempts_on,
    mark_due,
    receive_sigterm,
    saved_listening_copy_job,
    sigterm_while_asking_the_managers,
)

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")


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
