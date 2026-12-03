"""``session_bus.is_pygobject_available`` follows ``load_gio``."""

from __future__ import annotations

import pytest

from duotape import session_bus


@pytest.mark.parametrize(
    ("gio_modules", "expected_availability"),
    [((object(), object()), True), (None, False)],
)
def test_pygobject_is_available_exactly_when_load_gio_finds_it(
    monkeypatch: pytest.MonkeyPatch, gio_modules: tuple[object, object] | None, expected_availability: bool
) -> None:
    monkeypatch.setattr(session_bus, "load_gio", lambda: gio_modules)
    assert session_bus.is_pygobject_available() is expected_availability
