"""``duotape transcribe``: its call waits, its turn, its phase files, its mark, and how it says it is done."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

from duotape.button_notice import ButtonNotice, NoticeButton
from duotape.cli import main
from duotape.cli_dependencies import CliDependencies
from duotape.config import Settings
from duotape.due_work import DueKind
from duotape.notifications import Urgency
from duotape.package_data import ICON_APP, ICON_WARNING
from duotape.pipewire_graph import PipeWireError
from duotape.runtime_paths import RuntimePaths
from duotape.systemd_units import ManagerStopState
from duotape.transcribe_command import CALL_END_POLL_INTERVAL_S, CALL_END_WAIT_LIMIT_S
from duotape.transcription import TranscriptionError
from duotape.transcription_job import TranscriptionJob, write_transcription_job
from duotape.transcription_phase import TranscriptionPhase, TranscriptionProgress, read_live_phases
from test_cli import (
    MANAGER_ANSWERS_AND_MARK_KEPT,
    MARK_FAILURES,
    FakeSystem,
    attempts_on,
    fail_with_a_read_only_folder,
    live_phase_names,
    mark_due,
    receive_sigterm,
    sigterm_while_asking_the_managers,
)
from whisper_fakes import (
    WhisperRunNotes,
    fake_the_steps_before_whisper,
    whisper_that_finishes,
    whisper_that_reaches_its_limit,
)

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")


def test_transcribe_notifies_on_an_unexpected_error(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, desktop_notifications: list[str]
) -> None:
    # The transcription job runs unattended in its own unit; its notification is the only way it can say it failed.
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")

    def transcribe_with_a_bug(*_arguments: object, **_options: object) -> Path:
        raise KeyError("an unexpected shape in whisper's output")

    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe_with_a_bug)
    system = FakeSystem(paths)
    assert main(["transcribe", str(recording), "--notify"], system.dependencies()) == 1
    assert system.notifications == ["Transcription failed"]
    assert desktop_notifications == []


def test_a_transcription_job_is_read_from_its_file(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "de"))
    transcribed: list[tuple[Path, str]] = []

    def transcribe(recording_path: Path, language: str, *_arguments: object, **_options: object) -> Path:
        transcribed.append((recording_path, language))
        return recording_path.with_suffix(".md")

    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe)
    system = FakeSystem(paths)
    assert main(["transcribe", "--job", str(job_file)], system.dependencies()) == 0
    assert transcribed == [(recording, "de")]
    assert not job_file.exists()


def test_a_broken_transcription_job_is_reported(paths: RuntimePaths, desktop_notifications: list[str]) -> None:
    system = FakeSystem(paths)
    absent_job_file = paths.root / "transcription-job-absent.json"
    assert main(["transcribe", "--job", str(absent_job_file), "--notify"], system.dependencies()) == 1
    assert system.notifications == ["Transcription failed"]


def test_a_terminal_transcription_prints_its_progress_on_stderr(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")

    def transcribe_and_report(
        recording_path: Path, *_arguments: object, report_progress: Callable[[str], None]
    ) -> Path:
        report_progress("writing the transcript…")
        return recording_path.with_suffix(".md")

    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe_and_report)
    assert main(["transcribe", str(recording)], FakeSystem(paths).dependencies()) == 0
    assert "duotape: writing the transcript…" in capsys.readouterr().err


def test_a_job_prints_no_progress(paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    options_received: list[dict[str, object]] = []

    def transcribe(recording_path: Path, *_arguments: object, **options: object) -> Path:
        options_received.append(options)
        return recording_path.with_suffix(".md")

    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe)
    assert main(["transcribe", "--job", str(job_file)], FakeSystem(paths).dependencies()) == 0
    # No report_progress: only the time limit on whisper.cpp, which a job has and a terminal transcription has not.
    assert options_received == [{"limit_whisper_time": True}]


def test_a_missing_recording_is_reported_with_the_duotape_prefix(
    paths: RuntimePaths, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    absent_recording = tmp_path / "absent.mka"
    assert main(["transcribe", str(absent_recording)], FakeSystem(paths).dependencies()) == 1
    assert capsys.readouterr().err == f"duotape: no such recording: {absent_recording}\n"


def test_a_failed_transcription_is_reported_with_the_duotape_prefix(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # Its progress lines start with "duotape: ", so its failure line does too.
    from duotape.transcription import TranscriptionError

    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")
    failure = "whisper.cpp failed (exit 1): out of memory"

    def fail_to_transcribe(*_arguments: object, **_options: object) -> Path:
        raise TranscriptionError(failure)

    monkeypatch.setattr("duotape.transcription.transcribe_recording", fail_to_transcribe)
    assert main(["transcribe", str(recording)], FakeSystem(paths).dependencies()) == 1
    assert capsys.readouterr().err == f"duotape: {failure}\n"


def test_a_failed_transcription_shows_the_warning_icon(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "meeting.mka"
    recording.write_bytes(b"flac")

    def transcribe_with_a_bug(*_arguments: object, **_options: object) -> Path:
        raise KeyError("an unexpected shape in whisper's output")

    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe_with_a_bug)
    system = FakeSystem(paths)
    assert main(["transcribe", str(recording), "--notify"], system.dependencies()) == 1
    assert system.notification_icons == [ICON_WARNING]


def run_transcribe_command(
    paths: RuntimePaths,
    transcript: Path,
    command_line: Sequence[str],
    system: FakeSystem,
    monkeypatch: pytest.MonkeyPatch,
) -> int:
    """Run ``transcribe`` with a transcription that returns ``transcript``; the recording is made on the spot."""
    recording = transcript.parent / "meeting.mka"
    recording.parent.mkdir(parents=True, exist_ok=True)
    recording.write_bytes(b"flac")
    monkeypatch.setattr("duotape.transcription.transcribe_recording", lambda *_arguments, **_options: transcript)
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    arguments = [argument.replace("JOB", str(job_file)) for argument in command_line]
    return main(arguments, system.dependencies())


def test_transcript_ready_offers_open_transcript_and_open_folder(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "board-call" / "board-call_transcript.md"
    transcript.parent.mkdir()
    transcript.write_text("# Transcript", encoding="utf-8")
    system = FakeSystem(paths)
    assert (
        run_transcribe_command(paths, transcript, ["transcribe", "--job", "JOB", "--notify"], system, monkeypatch) == 0
    )
    ((notice, buttons),) = system.served
    assert notice.summary == "Transcript ready" and notice.body == str(transcript)
    assert (notice.icon, notice.urgency, notice.replaces_id) == (ICON_APP, Urgency.NORMAL, 0)
    assert [(b.label, b.target) for b in buttons] == [
        ("Open transcript", transcript),
        ("Open folder", transcript.parent),
    ]
    assert system.notifications == []


def test_transcript_ready_falls_back_without_buttons(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "board-call" / "board-call_transcript.md"
    transcript.parent.mkdir()
    transcript.write_text("# Transcript", encoding="utf-8")
    system = FakeSystem(paths)
    system.serve_buttons = lambda _notice, _buttons: False  # type: ignore[method-assign]
    assert (
        run_transcribe_command(paths, transcript, ["transcribe", "--job", "JOB", "--notify"], system, monkeypatch) == 0
    )
    assert system.notifications == ["Transcript ready"]


def test_a_terminal_transcribe_with_notify_does_not_wait_for_a_click(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "board-call" / "board-call_transcript.md"
    transcript.parent.mkdir()
    transcript.write_text("# Transcript", encoding="utf-8")
    recording = transcript.parent / "meeting.mka"
    recording.write_bytes(b"flac")
    monkeypatch.setattr("duotape.transcription.transcribe_recording", lambda *_arguments, **_options: transcript)
    system = FakeSystem(paths)
    assert main(["transcribe", str(recording), "--notify"], system.dependencies()) == 0
    assert system.served == [] and system.notifications == ["Transcript ready"]


def test_a_transcript_gone_before_the_buttons_gets_the_plain_notification(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    transcript = tmp_path / "board-call" / "board-call_transcript.md"  # never written: moved or deleted
    system = FakeSystem(paths)
    assert (
        run_transcribe_command(paths, transcript, ["transcribe", "--job", "JOB", "--notify"], system, monkeypatch) == 0
    )
    assert system.served == []
    assert system.notifications == ["Transcript ready"]


def record_phases_while_transcribing(
    paths: RuntimePaths, monkeypatch: pytest.MonkeyPatch, transcribe_outcome: Callable[[], Path]
) -> list[list[TranscriptionProgress]]:
    """Patch the wait and the transcription to read the phase files as they stand, and return what they saw."""
    seen: list[list[TranscriptionProgress]] = []

    def read_now() -> list[TranscriptionProgress]:
        return read_live_phases(paths, lambda _pid: True)

    def wait_for_call_end(*_arguments: object) -> float:
        seen.append(read_now())
        return 0.0

    def transcribe(*_arguments: object, **_options: object) -> Path:
        seen.append(read_now())
        return transcribe_outcome()

    monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", wait_for_call_end)
    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe)
    return seen


def test_the_unit_transcription_writes_waiting_then_making_and_removes_it(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "2026-12-02_0936_meeting" / "meeting.mka"
    recording.parent.mkdir()
    recording.write_bytes(b"flac")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    seen = record_phases_while_transcribing(paths, monkeypatch, lambda: recording.with_suffix(".md"))
    command_line = ["transcribe", "--job", str(job_file), "--wait-for-call-end"]
    assert main(command_line, FakeSystem(paths).dependencies()) == 0
    assert seen == [
        [TranscriptionProgress(TranscriptionPhase.WAITING, "09:36")],
        [TranscriptionProgress(TranscriptionPhase.WAITING, "09:36")],
        [TranscriptionProgress(TranscriptionPhase.MAKING, "09:36")],
    ]
    assert list(paths.root.glob("transcription-phase-*")) == []


def test_a_unit_transcription_without_waiting_writes_only_making(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "renamed-folder" / "meeting.mka"
    recording.parent.mkdir()
    recording.write_bytes(b"flac")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    seen = record_phases_while_transcribing(paths, monkeypatch, lambda: recording.with_suffix(".md"))
    assert main(["transcribe", "--job", str(job_file)], FakeSystem(paths).dependencies()) == 0
    assert seen == [[TranscriptionProgress(TranscriptionPhase.MAKING, "")]]


@pytest.mark.parametrize("failure", [TranscriptionError("no model"), RuntimeError("boom"), KeyboardInterrupt()])
def test_a_failed_unit_transcription_leaves_no_phase_file(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: BaseException
) -> None:
    recording = tmp_path / "2026-12-02_0936_meeting" / "meeting.mka"
    recording.parent.mkdir()
    recording.write_bytes(b"flac")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))

    def fail() -> Path:
        raise failure

    record_phases_while_transcribing(paths, monkeypatch, fail)
    # main turns a Ctrl-C into an exit code, after the phase file's removal.
    assert main(["transcribe", "--job", str(job_file)], FakeSystem(paths).dependencies()) != 0
    assert list(paths.root.glob("transcription-phase-*")) == []


def test_a_terminal_transcription_writes_no_phase(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "2026-12-02_0936_meeting" / "meeting.mka"
    recording.parent.mkdir()
    recording.write_bytes(b"flac")
    seen = record_phases_while_transcribing(paths, monkeypatch, lambda: recording.with_suffix(".md"))
    command_line = ["transcribe", str(recording), "--wait-for-call-end"]
    assert main(command_line, FakeSystem(paths).dependencies()) == 0
    assert seen == [[], []]


@pytest.mark.parametrize("stopped_during", ["the wait", "the transcription"])
def test_a_stopped_unit_transcription_removes_its_phase_file(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stopped_during: str
) -> None:
    recording = tmp_path / "2026-12-02_0936_meeting" / "meeting.mka"
    recording.parent.mkdir()
    recording.write_bytes(b"flac")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))

    def receive_sigterm(*_arguments: object, **_options: object) -> Path:
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the stop signal did not end the transcription")

    if stopped_during == "the wait":
        monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", receive_sigterm)
        monkeypatch.setattr("duotape.transcription.transcribe_recording", receive_sigterm)
    else:
        monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", lambda *_arguments: 0.0)
        monkeypatch.setattr("duotape.transcription.transcribe_recording", receive_sigterm)
    command_line = ["transcribe", "--job", str(job_file), "--wait-for-call-end"]
    previous_handler = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as stop:
        main(command_line, FakeSystem(paths).dependencies())
    assert stop.value.code == 128 + signal.SIGTERM
    assert list(paths.root.glob("transcription-phase-*")) == []
    assert signal.getsignal(signal.SIGTERM) == previous_handler


def test_a_phase_file_that_cannot_be_removed_does_not_change_the_result(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = tmp_path / "2026-12-02_0936_meeting" / "meeting.mka"
    recording.parent.mkdir()
    recording.write_bytes(b"flac")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    record_phases_while_transcribing(paths, monkeypatch, lambda: recording.with_suffix(".md"))

    def fail_to_remove(_paths: RuntimePaths, _pid: int) -> None:
        raise PermissionError("read-only")

    monkeypatch.setattr("duotape.transcribe_command.remove_phase", fail_to_remove)
    assert main(["transcribe", "--job", str(job_file)], FakeSystem(paths).dependencies()) == 0


def note_the_wait_and_the_transcription(
    system: FakeSystem, monkeypatch: pytest.MonkeyPatch, transcribe_outcome: Callable[[], Path]
) -> None:
    """Patch the wait for the call and the transcription to note, in the system's event log, the phase each began in."""

    def wait_for_call_end(*_arguments: object) -> float:
        system.job_events.append(f"wait for the call ({live_phase_names(system.paths)})")
        return 0.0

    def transcribe(*_arguments: object, **_options: object) -> Path:
        system.job_events.append(f"transcribe ({live_phase_names(system.paths)})")
        return transcribe_outcome()

    monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", wait_for_call_end)
    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe)


def make_dated_recording(tmp_path: Path) -> Path:
    recording = tmp_path / "2026-12-02_0936_meeting" / "meeting.mka"
    recording.parent.mkdir()
    recording.write_bytes(b"flac")
    return recording


def test_a_unit_transcription_takes_the_turn_after_the_call_and_before_making(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # One transcript at a time: a unit that waits for the turn still says it waits, and lets the turn go before
    # "Transcript ready", whose buttons it serves for up to 10 minutes.
    recording = make_dated_recording(tmp_path)
    transcript = recording.with_name("meeting_transcript.md")
    transcript.write_text("# Transcript", encoding="utf-8")
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    system = FakeSystem(paths)
    note_the_wait_and_the_transcription(system, monkeypatch, lambda: transcript)

    def serve_and_note(notice: ButtonNotice, _buttons: Sequence[NoticeButton]) -> bool:
        system.job_events.append(notice.summary)
        return True

    dependencies = system.dependencies()
    dependencies.serve_buttons = serve_and_note
    command_line = ["transcribe", "--job", str(job_file), "--wait-for-call-end", "--notify"]
    assert main(command_line, dependencies) == 0
    assert system.job_events == [
        "wait for the call (waiting)",
        "turn taken (waiting)",
        "wait for the call (waiting)",
        "transcribe (making)",
        "turn let go",
        "Transcript ready",
    ]


@pytest.mark.parametrize("failure", [TranscriptionError("no model"), RuntimeError("boom")])
def test_a_failed_unit_transcription_lets_the_turn_go(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    recording = make_dated_recording(tmp_path)
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    system = FakeSystem(paths)

    def fail() -> Path:
        raise failure

    note_the_wait_and_the_transcription(system, monkeypatch, fail)
    command_line = ["transcribe", "--job", str(job_file), "--wait-for-call-end", "--notify"]
    assert main(command_line, system.dependencies()) == 1
    assert system.job_events == [
        "wait for the call (waiting)",
        "turn taken (waiting)",
        "wait for the call (waiting)",
        "transcribe (making)",
        "turn let go",
    ]
    assert system.notifications == ["Transcription failed"]


@pytest.mark.parametrize("failure", [TranscriptionError("no model"), RuntimeError("boom")])
def test_a_failed_unit_transcription_clears_its_mark_and_reports_while_it_holds_the_turn(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    # The mark is cleared before the failure is reported, and both happen with the turn held and the phase file said.
    recording = make_dated_recording(tmp_path)
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    system = FakeSystem(paths)

    def fail() -> Path:
        raise failure

    def clear_and_note(_recording: Path, _kind: DueKind) -> None:
        system.job_events.append(f"mark cleared ({live_phase_names(paths)})")

    def notify_and_note(summary: str, *_arguments: object, **_options: object) -> None:
        system.job_events.append(f"{summary} ({live_phase_names(paths)})")

    note_the_wait_and_the_transcription(system, monkeypatch, fail)
    monkeypatch.setattr("duotape.transcribe_command.clear_the_due_mark", clear_and_note)
    dependencies = system.dependencies()
    dependencies.notify = notify_and_note
    assert main(["transcribe", "--job", str(job_file), "--notify"], dependencies) == 1
    assert system.job_events == [
        "turn taken (none)",
        "transcribe (making)",
        "mark cleared (making)",
        "Transcription failed (making)",
        "turn let go",
    ]
    assert list(paths.root.glob("transcription-phase-*")) == []


def test_a_unit_transcription_stopped_while_making_lets_the_turn_go(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_dated_recording(tmp_path)
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    system = FakeSystem(paths)

    def receive_sigterm() -> Path:
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the stop signal did not end the transcription")

    note_the_wait_and_the_transcription(system, monkeypatch, receive_sigterm)
    with pytest.raises(SystemExit) as stop:
        main(["transcribe", "--job", str(job_file), "--wait-for-call-end"], system.dependencies())
    assert stop.value.code == 128 + signal.SIGTERM
    assert system.job_events[-2:] == ["transcribe (making)", "turn let go"]


def test_a_unit_transcription_stopped_while_waiting_for_the_turn_ends_quietly(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A logout or a power-off stops a unit that waits for another's transcript: it ends at once, makes nothing, and
    # leaves no phase file for the tray.
    recording = make_dated_recording(tmp_path)
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    system = FakeSystem(paths)
    note_the_wait_and_the_transcription(system, monkeypatch, lambda: recording.with_suffix(".md"))

    @contextlib.contextmanager
    def turn_stopped_while_waiting(_paths: RuntimePaths) -> Iterator[None]:
        os.kill(os.getpid(), signal.SIGTERM)
        raise AssertionError("the stop signal did not end the wait for the turn")
        yield  # never reached; makes this a generator

    dependencies = system.dependencies()
    dependencies.hold_transcription_turn = turn_stopped_while_waiting
    with pytest.raises(SystemExit) as stop:
        main(["transcribe", "--job", str(job_file), "--wait-for-call-end", "--notify"], dependencies)
    assert stop.value.code == 128 + signal.SIGTERM
    assert system.job_events == ["wait for the call (waiting)"]
    assert system.notifications == []
    assert list(paths.root.glob("transcription-phase-*")) == []


class CallTimeline:
    """A monotonic clock that only the job's sleeps and its wait for the turn move, and the calls along it.

    Each check for a call is noted in the system's event log, with the clock, as is each sleep.
    """

    def __init__(self, system: FakeSystem, call_answers: Callable[[float], bool]) -> None:
        self.system = system
        self.now_s = 0.0
        self.slept_s = 0.0
        self.call_answers = call_answers

    def monotonic_clock(self) -> float:
        return self.now_s

    def sleep(self, seconds: float) -> None:
        self.system.job_events.append(f"sleep {seconds:.0f} s")
        self.now_s += seconds
        self.slept_s += seconds

    def is_call_running(self, _settings: Settings) -> bool:
        try:
            is_call = self.call_answers(self.now_s)
        except PipeWireError:
            self.system.job_events.append(f"call at {self.now_s:.0f} s: PipeWire unreadable")
            raise
        self.system.job_events.append(f"call at {self.now_s:.0f} s: {'yes' if is_call else 'no'}")
        return is_call

    def events_after_the_turn_is_taken(self) -> list[str]:
        """Return the event log from the turn's taking on."""
        job_events = self.system.job_events
        return job_events[job_events.index("turn taken (waiting)") :]

    def dependencies_waiting_for_the_turn(self, turn_wait_s: float) -> CliDependencies:
        """Return the system's dependencies with this timeline, and a turn that is free after ``turn_wait_s``."""

        @contextlib.contextmanager
        def hold_turn_after_a_wait(paths: RuntimePaths) -> Iterator[None]:
            self.now_s += turn_wait_s
            with self.system.hold_transcription_turn(paths):
                yield

        dependencies = self.system.dependencies()
        dependencies.monotonic_clock = self.monotonic_clock
        dependencies.sleep = self.sleep
        dependencies.is_call_running = self.is_call_running
        dependencies.hold_transcription_turn = hold_turn_after_a_wait
        return dependencies


def run_transcription_unit_on_a_timeline(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    call_answers: Callable[[float], bool],
    turn_wait_s: float,
) -> tuple[FakeSystem, CallTimeline]:
    """Run the transcription unit's command on a call timeline; the transcription notes when it began."""
    recording = make_dated_recording(tmp_path)
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    system = FakeSystem(paths)
    timeline = CallTimeline(system, call_answers)

    def transcribe(*_arguments: object, **_options: object) -> Path:
        system.job_events.append(f"transcribe at {timeline.now_s:.0f} s ({live_phase_names(paths)})")
        return recording.with_suffix(".md")

    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe)
    command_line = ["transcribe", "--job", str(job_file), "--wait-for-call-end"]
    assert main(command_line, timeline.dependencies_waiting_for_the_turn(turn_wait_s)) == 0
    return system, timeline


# How long a test's transcription waits for its turn, while another one is made.
TURN_WAIT_S = 600.0


def test_a_call_that_starts_while_the_job_waits_for_its_turn_holds_the_transcript_back(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The call ended, another transcription held the turn, and meanwhile a new call began: the turn is taken, but
    # the transcript waits for that call to end too, still saying it waits.
    call_end_s = TURN_WAIT_S + 2 * CALL_END_POLL_INTERVAL_S

    def is_in_the_new_call(now_s: float) -> bool:
        return TURN_WAIT_S <= now_s < call_end_s

    system, _timeline = run_transcription_unit_on_a_timeline(
        paths, tmp_path, monkeypatch, call_answers=is_in_the_new_call, turn_wait_s=TURN_WAIT_S
    )
    assert system.job_events == [
        "call at 0 s: no",
        "turn taken (waiting)",
        "call at 600 s: yes",
        "sleep 15 s",
        "call at 615 s: yes",
        "sleep 15 s",
        "call at 630 s: no",
        "transcribe at 630 s (making)",
        "turn let go",
    ]


# A wait for the turn longer than every wait for calls together: a CPU-only transcript of 2 h 15 min ahead of it.
LONG_TURN_WAIT_S = CALL_END_WAIT_LIMIT_S + 900.0


def test_a_call_after_a_long_wait_for_the_turn_still_holds_the_transcript_back(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only time spent waiting for calls counts against their 2 hours; the wait for the turn does not.
    call_end_s = LONG_TURN_WAIT_S + 2 * CALL_END_POLL_INTERVAL_S

    def is_in_the_new_call(now_s: float) -> bool:
        return LONG_TURN_WAIT_S <= now_s < call_end_s

    system, _timeline = run_transcription_unit_on_a_timeline(
        paths, tmp_path, monkeypatch, call_answers=is_in_the_new_call, turn_wait_s=LONG_TURN_WAIT_S
    )
    assert system.job_events == [
        "call at 0 s: no",
        "turn taken (waiting)",
        "call at 8100 s: yes",
        "sleep 15 s",
        "call at 8115 s: yes",
        "sleep 15 s",
        "call at 8130 s: no",
        "transcribe at 8130 s (making)",
        "turn let go",
    ]


def test_the_waits_for_calls_share_one_budget_of_2_hours(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The README promises a transcript after at most 2 hours of waiting for calls: the wait after the turn gets what
    # the first one left, and does not start the 2 hours again.
    first_call_end_s = CALL_END_WAIT_LIMIT_S - 2 * CALL_END_POLL_INTERVAL_S
    second_call_start_s = first_call_end_s + TURN_WAIT_S

    def is_in_a_call(now_s: float) -> bool:
        return now_s < first_call_end_s or now_s >= second_call_start_s

    _system, timeline = run_transcription_unit_on_a_timeline(
        paths, tmp_path, monkeypatch, call_answers=is_in_a_call, turn_wait_s=TURN_WAIT_S
    )
    assert timeline.events_after_the_turn_is_taken() == [
        "turn taken (waiting)",
        "call at 7770 s: yes",
        "sleep 15 s",
        "call at 7785 s: yes",
        "sleep 15 s",
        "transcribe at 7800 s (making)",
        "turn let go",
    ]
    assert timeline.slept_s == CALL_END_WAIT_LIMIT_S


def test_a_first_wait_that_used_the_whole_budget_leaves_no_wait_after_the_turn(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _system, timeline = run_transcription_unit_on_a_timeline(
        paths, tmp_path, monkeypatch, call_answers=lambda _now_s: True, turn_wait_s=TURN_WAIT_S
    )
    assert timeline.events_after_the_turn_is_taken() == [
        "turn taken (waiting)",
        "transcribe at 7800 s (making)",
        "turn let go",
    ]
    assert timeline.slept_s == CALL_END_WAIT_LIMIT_S


@pytest.mark.parametrize("unreadable_check_s", [0.0, TURN_WAIT_S])
def test_pipewire_that_cannot_be_read_in_either_wait_lets_the_transcript_be_made(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unreadable_check_s: float
) -> None:
    # As before the turn: a call that cannot be checked for is not waited for. The transcript is still made under
    # the turn.
    def is_in_a_call(now_s: float) -> bool:
        if now_s == unreadable_check_s:
            raise PipeWireError("pw-dump did not answer")
        return False

    system, _timeline = run_transcription_unit_on_a_timeline(
        paths, tmp_path, monkeypatch, call_answers=is_in_a_call, turn_wait_s=TURN_WAIT_S
    )
    first_check = "call at 0 s: PipeWire unreadable" if unreadable_check_s == 0.0 else "call at 0 s: no"
    second_check = "call at 600 s: PipeWire unreadable" if unreadable_check_s == TURN_WAIT_S else "call at 600 s: no"
    assert system.job_events == [
        first_check,
        "turn taken (waiting)",
        second_check,
        "transcribe at 600 s (making)",
        "turn let go",
    ]


def test_a_terminal_transcription_takes_no_turn(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Waiting for the turn in a terminal would need words of its own to say so.
    recording = make_dated_recording(tmp_path)
    system = FakeSystem(paths)
    note_the_wait_and_the_transcription(system, monkeypatch, lambda: recording.with_suffix(".md"))
    assert main(["transcribe", str(recording), "--wait-for-call-end"], system.dependencies()) == 0
    assert system.job_events == ["wait for the call (none)", "transcribe (none)"]


def note_attempts_while_transcribing(
    recording: Path, monkeypatch: pytest.MonkeyPatch, transcribe_outcome: Callable[[], Path]
) -> list[str]:
    """Patch the waits for the call and the transcription to note the attempts the mark held as each began."""
    seen: list[str] = []

    def wait_for_call_end(*_arguments: object) -> float:
        seen.append(f"wait ({attempts_on(recording, DueKind.TRANSCRIPT)})")
        return 0.0

    def transcribe(*_arguments: object, **_options: object) -> Path:
        seen.append(f"transcribe ({attempts_on(recording, DueKind.TRANSCRIPT)})")
        return transcribe_outcome()

    monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", wait_for_call_end)
    monkeypatch.setattr("duotape.transcription.transcribe_recording", transcribe)
    return seen


def unit_transcription_command_line(paths: RuntimePaths, recording: Path) -> list[str]:
    """Return the transcription unit's command line for a job on ``recording``."""
    job_file = write_transcription_job(paths, TranscriptionJob(recording, "en"))
    return ["transcribe", "--job", str(job_file), "--wait-for-call-end", "--notify"]


def test_a_unit_transcription_counts_an_attempt_only_once_it_begins_making(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A run that waits for a call, or for its turn, has done nothing yet: stopped then, it costs no attempt.
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT)
    transcript = recording.with_name("meeting_transcript.md")
    seen = note_attempts_while_transcribing(recording, monkeypatch, lambda: transcript)
    assert main(unit_transcription_command_line(paths, recording), FakeSystem(paths).dependencies()) == 0
    assert seen == ["wait (0)", "wait (0)", "transcribe (1)"]


def test_a_written_transcript_clears_its_mark_before_transcript_ready(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT, attempts=1)
    transcript = recording.with_name("meeting_transcript.md")
    transcript.write_text("# Transcript", encoding="utf-8")
    note_attempts_while_transcribing(recording, monkeypatch, lambda: transcript)
    system = FakeSystem(paths)
    attempts_at_the_buttons: list[int | None] = []

    def serve_and_note(_notice: ButtonNotice, _buttons: Sequence[NoticeButton]) -> bool:
        attempts_at_the_buttons.append(attempts_on(recording, DueKind.TRANSCRIPT))
        return True

    dependencies = system.dependencies()
    dependencies.serve_buttons = serve_and_note
    assert main(unit_transcription_command_line(paths, recording), dependencies) == 0
    assert attempts_at_the_buttons == [None]


@pytest.mark.parametrize("failure", [TranscriptionError("no model"), RuntimeError("boom")])
def test_a_failed_unit_transcription_clears_its_mark_and_says_so(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: Exception
) -> None:
    # A reported failure is final, as after a stop: tried again, it would say "Transcription failed" at every start.
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT)

    def fail() -> Path:
        raise failure

    note_attempts_while_transcribing(recording, monkeypatch, fail)
    system = FakeSystem(paths)
    attempts_at_the_notice: list[int | None] = []
    dependencies = system.dependencies()

    def notify_and_note(summary: str, body: str, *urgency: Any, **options: Any) -> None:
        attempts_at_the_notice.append(attempts_on(recording, DueKind.TRANSCRIPT))
        system.record_notification(summary, body, *urgency, **options)

    dependencies.notify = notify_and_note
    assert main(unit_transcription_command_line(paths, recording), dependencies) == 1
    assert system.notifications == ["Transcription failed"]
    assert attempts_at_the_notice == [None]


TEN_MINUTES_S = 10 * 60
FORTY_MINUTES_S = 40 * 60
TEN_MINUTE_STOP_MESSAGE = (
    "whisper.cpp was still working after 40 minutes on 10 minutes of audio, so it was stopped. "
    "To try again without a time limit, run duotape transcribe on the recording."
)


def test_a_unit_transcription_stopped_at_its_time_limit_is_reported_and_not_tried_again(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A hung whisper.cpp would hold up every later transcript, since they are made one at a time.
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT)
    fake_the_steps_before_whisper(monkeypatch, tmp_path / "model.bin", {"Me": TEN_MINUTES_S, "Them": TEN_MINUTES_S})
    noted_runs: WhisperRunNotes = []
    monkeypatch.setattr("duotape.transcription.run_with_time_limit", whisper_that_reaches_its_limit(noted_runs))
    monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", lambda *_arguments: 0.0)
    system = FakeSystem(paths)
    notification_bodies: list[str] = []
    dependencies = system.dependencies()

    def notify_and_note(summary: str, body: str, *urgency: Any, **options: Any) -> None:
        notification_bodies.append(body)
        system.record_notification(summary, body, *urgency, **options)

    dependencies.notify = notify_and_note
    assert main(unit_transcription_command_line(paths, recording), dependencies) == 1
    assert [time_limit_s for _command, time_limit_s in noted_runs] == [FORTY_MINUTES_S]
    assert system.notifications == ["Transcription failed"]
    assert notification_bodies == [TEN_MINUTE_STOP_MESSAGE]
    # Not tried again: its mark is gone, so no catch-up starts it.
    assert attempts_on(recording, DueKind.TRANSCRIPT) is None
    # Its work folder, with the copy of the meeting's audio, went with it.
    assert sorted(entry.name for entry in recording.parent.iterdir()) == [recording.name]


def test_a_transcription_typed_in_a_terminal_runs_whisper_without_a_time_limit(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_dated_recording(tmp_path)
    fake_the_steps_before_whisper(monkeypatch, tmp_path / "model.bin", {"Me": TEN_MINUTES_S, "Them": TEN_MINUTES_S})
    noted_runs: WhisperRunNotes = []
    monkeypatch.setattr("duotape.transcription.run_with_time_limit", whisper_that_finishes(noted_runs))
    assert main(["transcribe", str(recording)], FakeSystem(paths).dependencies()) == 0
    assert [time_limit_s for _command, time_limit_s in noted_runs] == [None, None]


# Where a stop signal finds the transcription unit, and the attempts its mark holds then.
TRANSCRIPTION_STOP_MOMENTS = [("the wait for the call", 0), ("the wait for the turn", 0), ("the transcription", 1)]


@contextlib.contextmanager
def turn_stopped_while_waiting(_paths: RuntimePaths) -> Iterator[None]:
    """Stand in for the transcription turn, stopped by the unit's stop signal while it waits."""
    receive_sigterm()
    yield  # never reached; makes this a generator


@pytest.mark.parametrize(("manager_stop_state", "is_mark_kept"), MANAGER_ANSWERS_AND_MARK_KEPT)
@pytest.mark.parametrize(("stopped_during", "attempts_left"), TRANSCRIPTION_STOP_MOMENTS)
def test_a_stopped_unit_transcription_keeps_its_mark_unless_stopped_by_hand(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stopped_during: str,
    attempts_left: int,
    manager_stop_state: ManagerStopState,
    is_mark_kept: bool,
) -> None:
    # Every stop is SIGTERM; the managers tell a logout or a power-off from `systemctl --user stop`.
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT)
    system = FakeSystem(paths)
    system.manager_stop_state = manager_stop_state
    dependencies = system.dependencies()
    if stopped_during == "the wait for the call":
        monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", receive_sigterm)
    else:
        monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", lambda *_arguments: 0.0)
    if stopped_during == "the wait for the turn":
        dependencies.hold_transcription_turn = turn_stopped_while_waiting
    monkeypatch.setattr("duotape.transcription.transcribe_recording", receive_sigterm)
    previous_handler = signal.getsignal(signal.SIGTERM)
    with pytest.raises(SystemExit) as stop:
        main(unit_transcription_command_line(paths, recording), dependencies)
    assert stop.value.code == 128 + signal.SIGTERM
    assert signal.getsignal(signal.SIGTERM) == previous_handler
    assert attempts_on(recording, DueKind.TRANSCRIPT) == (attempts_left if is_mark_kept else None)
    assert system.manager_stop_questions == 1
    assert system.notifications == []  # a stop shows nothing, whoever asked for it


def test_a_unit_transcription_of_a_missing_recording_keeps_its_mark(paths: RuntimePaths, tmp_path: Path) -> None:
    recording = make_dated_recording(tmp_path)
    command_line = unit_transcription_command_line(paths, recording)
    mark_due(recording, DueKind.TRANSCRIPT)
    recording.unlink()
    assert main(command_line, FakeSystem(paths).dependencies()) == 1
    assert attempts_on(recording, DueKind.TRANSCRIPT) == 0


def test_a_terminal_transcription_leaves_the_mark_alone(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT)
    note_attempts_while_transcribing(recording, monkeypatch, lambda: recording.with_name("meeting_transcript.md"))
    assert main(["transcribe", str(recording)], FakeSystem(paths).dependencies()) == 0
    assert attempts_on(recording, DueKind.TRANSCRIPT) == 0


def test_a_unit_transcription_without_a_mark_writes_none(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    recording = make_dated_recording(tmp_path)
    note_attempts_while_transcribing(recording, monkeypatch, lambda: recording.with_name("meeting_transcript.md"))
    assert main(unit_transcription_command_line(paths, recording), FakeSystem(paths).dependencies()) == 0
    assert [path.name for path in recording.parent.iterdir()] == [recording.name]


@pytest.mark.parametrize("mark_failure", MARK_FAILURES)
def test_a_mark_that_cannot_be_counted_or_cleared_does_not_change_the_transcription(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    mark_failure: Callable[..., None],
) -> None:
    recording = make_dated_recording(tmp_path)
    transcript = recording.with_name("meeting_transcript.md")
    transcript.write_text("# Transcript", encoding="utf-8")
    note_attempts_while_transcribing(recording, monkeypatch, lambda: transcript)
    monkeypatch.setattr("duotape.job_marks.count_attempt", mark_failure)
    monkeypatch.setattr("duotape.job_marks.clear_due_mark", mark_failure)
    system = FakeSystem(paths)
    with caplog.at_level(logging.WARNING, logger="duotape"):
        assert main(unit_transcription_command_line(paths, recording), system.dependencies()) == 0
    assert [notice.summary for notice, _buttons in system.served] == ["Transcript ready"]
    assert "cannot count an attempt on the transcript mark" in caplog.text
    assert "cannot remove the transcript mark" in caplog.text
    assert "board-call" not in caplog.text


def test_a_mark_warning_is_logged_as_duotape(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # caplog's `logger="duotape"` also captures its children, so the logger's exact name is checked on the record.
    recording = make_dated_recording(tmp_path)
    transcript = recording.with_name("meeting_transcript.md")
    transcript.write_text("# Transcript", encoding="utf-8")
    note_attempts_while_transcribing(recording, monkeypatch, lambda: transcript)
    monkeypatch.setattr("duotape.job_marks.count_attempt", fail_with_a_read_only_folder)
    with caplog.at_level(logging.WARNING, logger="duotape"):
        assert main(unit_transcription_command_line(paths, recording), FakeSystem(paths).dependencies()) == 0
    mark_warnings = [record for record in caplog.records if "cannot count an attempt" in record.getMessage()]
    assert [record.name for record in mark_warnings] == ["duotape"]


def test_a_second_stop_signal_during_the_transcriptions_check_keeps_its_mark(
    paths: RuntimePaths,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    previous_stop_signal_handler: Callable[[int, object], None],
) -> None:
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT)
    monkeypatch.setattr("duotape.transcribe_command._wait_for_call_end", lambda *_arguments: 0.0)
    monkeypatch.setattr("duotape.transcription.transcribe_recording", receive_sigterm)
    dependencies = FakeSystem(paths).dependencies()
    dependencies.read_manager_stop_state = sigterm_while_asking_the_managers
    with pytest.raises(SystemExit) as stop:
        main(unit_transcription_command_line(paths, recording), dependencies)
    assert stop.value.code == 128 + signal.SIGTERM
    assert attempts_on(recording, DueKind.TRANSCRIPT) == 1
    assert signal.getsignal(signal.SIGTERM) is previous_stop_signal_handler


def test_a_finished_job_never_asks_the_managers(
    paths: RuntimePaths, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only a stop signal makes a job ask, so a power-off has nothing to wait for otherwise.
    recording = make_dated_recording(tmp_path)
    mark_due(recording, DueKind.TRANSCRIPT)
    transcript = recording.with_name("meeting_transcript.md")
    note_attempts_while_transcribing(recording, monkeypatch, lambda: transcript)
    system = FakeSystem(paths)
    assert main(unit_transcription_command_line(paths, recording), system.dependencies()) == 0
    assert system.manager_stop_questions == 0
