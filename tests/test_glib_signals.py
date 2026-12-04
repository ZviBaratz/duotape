"""Listening for a stop signal in GLib's main loop, through GLibUnix where GLib has it and the old name before 2.80."""

from __future__ import annotations

import signal
import warnings
from dataclasses import dataclass, field

import pytest

from duotape import glib_signals

FAKE_PRIORITY_HIGH = -100
FAKE_SOURCE_ID = 7


def on_signal() -> bool:
    return True


@dataclass
class RecordingSignalAdder:
    """Stands in for ``GLib`` (``unix_signal_add``) or ``GLibUnix`` (``signal_add``), noting each source added."""

    PRIORITY_HIGH: int = FAKE_PRIORITY_HIGH
    added_sources: list[tuple[int, int, object]] = field(default_factory=list)

    def unix_signal_add(self, priority: int, signal_number: int, handler: object) -> int:
        self.added_sources.append((priority, signal_number, handler))
        return FAKE_SOURCE_ID

    def signal_add(self, priority: int, signal_number: int, handler: object) -> int:
        self.added_sources.append((priority, signal_number, handler))
        return FAKE_SOURCE_ID


def test_glib_unix_adds_the_source_where_glib_has_it(monkeypatch: pytest.MonkeyPatch) -> None:
    glib = RecordingSignalAdder()
    glib_unix = RecordingSignalAdder()
    monkeypatch.setattr(glib_signals, "load_glib_unix", lambda: glib_unix)

    source_id = glib_signals.add_unix_signal_source(glib, signal.SIGTERM, on_signal)

    assert source_id == FAKE_SOURCE_ID
    assert glib_unix.added_sources == [(FAKE_PRIORITY_HIGH, signal.SIGTERM, on_signal)]
    assert glib.added_sources == []


def test_glib_before_2_80_adds_the_source_under_its_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    glib = RecordingSignalAdder()
    monkeypatch.setattr(glib_signals, "load_glib_unix", lambda: None)

    source_id = glib_signals.add_unix_signal_source(glib, signal.SIGINT, on_signal)

    assert source_id == FAKE_SOURCE_ID
    assert glib.added_sources == [(FAKE_PRIORITY_HIGH, signal.SIGINT, on_signal)]


def test_this_systems_glib_adds_the_source_without_a_deprecation_warning() -> None:
    glib_module = pytest.importorskip("gi.repository.GLib")
    if glib_signals.load_glib_unix() is None:
        pytest.skip("GLib before 2.80 has no GLibUnix")

    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always")
        source_id = glib_signals.add_unix_signal_source(glib_module, signal.SIGUSR1, on_signal)
    glib_module.source_remove(source_id)

    assert [str(warning.message) for warning in caught_warnings] == []
