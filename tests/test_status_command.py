"""``duotape status``: what a recording is doing, for how long, with what and where, and how the last session ended."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from duotape.cli import main
from duotape.runtime_paths import RuntimePaths
from duotape.session_state import SessionPhase, SessionStatus, write_status
from duotape.session_wait import elapsed_seconds_since
from test_cli import DISCARD_ITEMS_LEFT, FAKE_NOW_S, FakeSystem

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")

# The keys `status --json` printed before it gained `elapsed_seconds`; status bars read them.
OLD_JSON_KEYS = {
    "phase",
    "mode",
    "started_at",
    "folder",
    "microphone",
    "speaker",
    "warnings",
    "video_note",
    "updated_at",
    "active",
    "unit_state",
}


def test_status_json_reports_an_active_recording(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.RECORDING, "audio", "2026-11-24T14:00", "/r/x"))
    main(["status", "--json"], FakeSystem(paths, unit_state="active").dependencies())
    reported = json.loads(capsys.readouterr().out)
    assert reported["active"] is True
    assert reported["phase"] == "recording"


def started_seconds_ago(seconds: int) -> str:
    """Return the ISO ``started_at`` of a session that began ``seconds`` before the fake clock's now.

    Parameters
    ----------
    seconds
        How long ago the session started; negative for a start in the future.

    Returns
    -------
    str
        A naive local timestamp, as the supervisor writes it.
    """
    return datetime.fromtimestamp(FAKE_NOW_S - seconds).isoformat(timespec="seconds")


def write_recording_status(paths: RuntimePaths, **overrides: object) -> None:
    """Write the status file of a session recording with a USB headset and a Bluetooth speaker, started 12:34 ago.

    Parameters
    ----------
    paths
        Where the status file is written.
    **overrides
        Fields to change; ``phase`` and ``started_at`` are the other two inputs, the rest are ``SessionStatus`` fields.
    """
    fields = {
        "microphone": "alsa_input.usb-headset",
        "speaker": "bluez_output.AA_BB_CC_DD_EE_FF.1",
        "microphone_description": "USB Headset",
        "speaker_description": "Bluetooth Headphones",
        **overrides,
    }
    phase = fields.pop("phase", SessionPhase.RECORDING)
    started_at = fields.pop("started_at", started_seconds_ago(754))
    write_status(paths.status_file, SessionStatus(phase, "audio", started_at, "/r/x", **fields))


def test_status_while_recording_says_how_long_with_what_and_where(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    write_recording_status(paths)
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines() == [
        "Recording 12:34 · audio only",
        "microphone: USB Headset",
        "speaker: Bluetooth Headphones",
        "folder: /r/x",
    ]


def test_status_json_keeps_its_fields_and_adds_the_elapsed_seconds(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    write_recording_status(paths)
    main(["status", "--json"], FakeSystem(paths, unit_state="active").dependencies())
    reported = json.loads(capsys.readouterr().out)
    assert reported.keys() >= OLD_JSON_KEYS
    assert reported["elapsed_seconds"] == 754
    assert reported["microphone"] == "alsa_input.usb-headset"


def test_status_json_has_no_elapsed_seconds_when_nothing_is_running(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    write_recording_status(paths)
    main(["status", "--json"], FakeSystem(paths, unit_state="inactive").dependencies())
    assert "elapsed_seconds" not in json.loads(capsys.readouterr().out)


def test_a_status_written_before_descriptions_shows_node_names(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    older_status = {
        "phase": "recording",
        "mode": "audio",
        "started_at": started_seconds_ago(5),
        "folder": "/r/x",
        "microphone": "alsa_input.usb-headset",
        "speaker": "alsa_output.pci-speakers",
        "warnings": [],
        "video_note": "",
        "updated_at": "",
    }
    paths.status_file.write_text(json.dumps(older_status), encoding="utf-8")
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines() == [
        "Recording 00:05 · audio only",
        "microphone: alsa_input.usb-headset",
        "speaker: alsa_output.pci-speakers",
        "folder: /r/x",
    ]


@pytest.mark.parametrize(
    ("phase", "first_line"),
    [
        (SessionPhase.STOPPING, "Saving…"),
        (SessionPhase.STARTING, "Starting…"),
    ],
)
def test_status_names_the_phases_in_words(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], phase: SessionPhase, first_line: str
) -> None:
    write_recording_status(paths, phase=phase)
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines()[0] == first_line


def test_status_while_starting_skips_the_lines_that_are_not_known_yet(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # The mark `duotape start` writes has no devices and no folder; the mode is the requested one, so it is not shown.
    write_status(paths.status_file, SessionStatus(SessionPhase.STARTING, "video", started_seconds_ago(1), folder=""))
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines() == ["Starting…"]


def test_status_while_starting_shows_the_devices_once_they_are_known(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    write_recording_status(paths, phase=SessionPhase.STARTING)
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines() == [
        "Starting…",
        "microphone: USB Headset",
        "speaker: Bluetooth Headphones",
        "folder: /r/x",
    ]


def test_status_names_no_time_when_the_start_cannot_be_read(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    write_recording_status(paths, started_at="not a time")
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines()[0] == "Recording · audio only"


def test_status_names_no_time_when_the_start_is_not_a_string(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # A hand-edited status file; duotape itself never writes one.
    write_recording_status(paths, started_at=None)
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines()[0] == "Recording · audio only"


def test_status_names_warnings_in_words(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    write_recording_status(paths, warnings=["mic-silent", "something else"], video_note="only 3 GB free")
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines()[4:] == [
        "warning: Your microphone seems dead",
        "warning: something else",
        "video: only 3 GB free",
    ]


def test_elapsed_seconds_treats_a_naive_start_as_local_time_and_rejects_nonsense() -> None:
    assert elapsed_seconds_since(started_seconds_ago(90), FAKE_NOW_S) == 90
    assert elapsed_seconds_since(started_seconds_ago(-10), FAKE_NOW_S) == 0
    assert elapsed_seconds_since(None, FAKE_NOW_S) is None  # type: ignore[arg-type]
    assert elapsed_seconds_since("not a time", FAKE_NOW_S) is None


def test_status_names_the_last_sessions_folder(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "audio", "2026-11-24T14:00", "/r/x"))
    main(["status"], FakeSystem(paths, unit_state="inactive").dependencies())
    assert capsys.readouterr().out == "not recording (last session: saved, /r/x)\n"


def test_status_of_a_last_session_without_a_folder_has_no_dangling_comma(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    # A cancelled start, or one that failed before it had a meeting folder.
    write_status(paths.status_file, SessionStatus(SessionPhase.CANCELLED, "video", "2026-11-24T14:00", ""))
    main(["status"], FakeSystem(paths, unit_state="inactive").dependencies())
    assert capsys.readouterr().out == "not recording (last session: cancelled)\n"


def test_status_calls_a_clean_discards_last_session_discarded(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    discard_status = SessionStatus(SessionPhase.CANCELLED, "audio", "2026-11-24T14:00", "", is_discard_requested=True)
    write_status(paths.status_file, discard_status)
    main(["status"], FakeSystem(paths, unit_state="inactive").dependencies())
    assert capsys.readouterr().out == "not recording (last session: discarded)\n"


def test_status_names_the_folder_a_discard_left_items_in(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    discard_status = SessionStatus(
        SessionPhase.CANCELLED,
        "audio",
        "2026-11-24T14:00",
        "/r/x",
        warnings=DISCARD_ITEMS_LEFT,
        is_discard_requested=True,
    )
    write_status(paths.status_file, discard_status)
    main(["status"], FakeSystem(paths, unit_state="inactive").dependencies())
    assert capsys.readouterr().out == "not recording (last session: discarded, /r/x)\n"


def test_status_json_keeps_a_discards_phase_cancelled(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    discard_status = SessionStatus(SessionPhase.CANCELLED, "audio", "2026-11-24T14:00", "", is_discard_requested=True)
    write_status(paths.status_file, discard_status)
    main(["status", "--json"], FakeSystem(paths, unit_state="inactive").dependencies())
    assert json.loads(capsys.readouterr().out)["phase"] == "cancelled"


def test_status_during_a_discard_says_discarding(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    write_recording_status(paths, phase=SessionPhase.STOPPING, is_discard_requested=True)
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out.splitlines()[0] == "Discarding…"


@pytest.mark.parametrize(
    ("ended_status", "expected_line"),
    [
        (
            SessionStatus(SessionPhase.CANCELLED, "audio", "2026-11-24T14:00", "", is_discard_requested=True),
            "not recording (last session: discarded)",
        ),
        (
            SessionStatus(SessionPhase.CANCELLED, "audio", "2026-11-24T14:00", ""),
            "not recording (last session: cancelled)",
        ),
        (
            SessionStatus(SessionPhase.SAVED, "audio", "2026-11-24T14:00", "/r/x"),
            "not recording (last session: saved, /r/x)",
        ),
        (
            SessionStatus(SessionPhase.FAILED, "audio", "2026-11-24T14:00", "/r/x"),
            "not recording (last session: failed, /r/x)",
        ),
    ],
    ids=["discarded", "cancelled", "saved", "failed"],
)
def test_status_of_a_session_whose_end_is_written_says_how_it_ended_while_its_unit_exits(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], ended_status: SessionStatus, expected_line: str
) -> None:
    # The supervisor writes the end, then starts the transcript's and listening copy's units or deletes the files left
    # by a discard, and only then exits: the unit is still active for that moment.
    write_status(paths.status_file, ended_status)
    main(["status"], FakeSystem(paths, unit_state="active").dependencies())
    assert capsys.readouterr().out == f"{expected_line}\n"


def test_status_json_of_a_session_whose_end_is_written_keeps_the_units_state(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    write_status(paths.status_file, SessionStatus(SessionPhase.SAVED, "audio", "2026-11-24T14:00", "/r/x"))
    main(["status", "--json"], FakeSystem(paths, unit_state="active").dependencies())
    reported = json.loads(capsys.readouterr().out)
    assert (reported["phase"], reported["active"]) == ("saved", True)
