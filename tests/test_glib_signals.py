"""Listening for a stop signal in GLib's main loop: through ``GLibUnix.signal_add`` where it exists, else GLib's."""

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
class FakeGLib:
    """Stands in for PyGObject's GLib: the priority, and the signal source under its old name."""

    PRIORITY_HIGH: int = FAKE_PRIORITY_HIGH
    added_sources: list[tuple[int, int, object]] = field(default_factory=list)

    def unix_signal_add(self, priority: int, signal_number: int, handler: object) -> int:
        self.added_sources.append((priority, signal_number, handler))
        return FAKE_SOURCE_ID


@dataclass
class FakeGLibUnixWithSignalAdd:
    """GLibUnix from GLib 2.88: it has ``signal_add``, and no priorities of its own."""

    added_sources: list[tuple[int, int, object]] = field(default_factory=list)

    def signal_add(self, priority: int, signal_number: int, handler: object) -> int:
        self.added_sources.append((priority, signal_number, handler))
        return FAKE_SOURCE_ID


class FakeGLibUnixWithoutSignalAdd:
    """GLibUnix from GLib 2.80 to 2.86: the namespace loads, but names the source only ``signal_add_full``."""

    def signal_add_full(self, priority: int, signal_number: int, handler: object) -> int:
        raise AssertionError("signal_add_full is never called")


def test_glib_2_88_adds_the_source_through_glib_unix(monkeypatch: pytest.MonkeyPatch) -> None:
    glib = FakeGLib()
    glib_unix = FakeGLibUnixWithSignalAdd()
    monkeypatch.setattr(glib_signals, "load_glib_unix", lambda: glib_unix)

    source_id = glib_signals.add_unix_signal_source(glib, signal.SIGTERM, on_signal)

    assert source_id == FAKE_SOURCE_ID
    assert glib_unix.added_sources == [(FAKE_PRIORITY_HIGH, signal.SIGTERM, on_signal)]
    assert glib.added_sources == []


def test_glib_2_80_to_2_86_adds_the_source_under_the_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    glib = FakeGLib()
    monkeypatch.setattr(glib_signals, "load_glib_unix", FakeGLibUnixWithoutSignalAdd)

    source_id = glib_signals.add_unix_signal_source(glib, signal.SIGTERM, on_signal)

    assert source_id == FAKE_SOURCE_ID
    assert glib.added_sources == [(FAKE_PRIORITY_HIGH, signal.SIGTERM, on_signal)]


def test_glib_without_glib_unix_adds_the_source_under_the_old_name(monkeypatch: pytest.MonkeyPatch) -> None:
    glib = FakeGLib()
    monkeypatch.setattr(glib_signals, "load_glib_unix", lambda: None)

    source_id = glib_signals.add_unix_signal_source(glib, signal.SIGINT, on_signal)

    assert source_id == FAKE_SOURCE_ID
    assert glib.added_sources == [(FAKE_PRIORITY_HIGH, signal.SIGINT, on_signal)]


def test_this_systems_glib_adds_the_source_without_a_warning() -> None:
    glib_module = pytest.importorskip("gi.repository.GLib")

    with warnings.catch_warnings(record=True) as caught_warnings:
        warnings.simplefilter("always")
        source_id = glib_signals.add_unix_signal_source(glib_module, signal.SIGUSR1, on_signal)
    glib_module.source_remove(source_id)

    assert source_id > 0
    assert [str(warning.message) for warning in caught_warnings] == []
