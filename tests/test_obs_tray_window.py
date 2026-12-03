"""Showing OBS's hidden window through its own tray menu (OBS 32.1 ignores close requests while hidden)."""

from __future__ import annotations

from pathlib import Path

import pytest

from duotape.obs_installation import ENGLISH_TRAY_LABELS, TrayLabels
from duotape.obs_tray_window import parse_item_address, show_obs_unit_window, show_obs_window_from_tray

OBS_PROCESS_ID = 4242
OBS_BUS_NAME = ":1.793"
OBS_ITEM = f"{OBS_BUS_NAME}/StatusNotifierItem"
BROWSER_ITEM = ":1.84/org/chromium/StatusNotifierItem/1"
OBS_MENU = [(19, "Show"), (18, ""), (13, "Start Recording"), (9, "Exit")]
GERMAN_OBS_MENU = [(19, "Anzeigen"), (18, ""), (13, "Aufnahme starten"), (9, "Beenden")]
# What OBS's English and German locale files give.
ENGLISH_AND_GERMAN_LABELS = TrayLabels(show=frozenset({"Show", "Anzeigen"}), hide=frozenset({"Hide", "Verstecken"}))


class FakeTrayMenuBus:
    """Plays the session bus: a tray watcher with a browser's item and OBS's item."""

    def __init__(self, *, menu: list[tuple[int, str]] | None = None, items: list[str] | None = None) -> None:
        self.owner_by_bus_name = {":1.84": 1111, OBS_BUS_NAME: OBS_PROCESS_ID}
        self.items = [BROWSER_ITEM, OBS_ITEM] if items is None else items
        self.menu = OBS_MENU if menu is None else menu
        self.clicks: list[tuple[str, str, int]] = []

    def registered_items(self) -> list[str]:
        return self.items

    def owner_process_id(self, bus_name: str) -> int | None:
        return self.owner_by_bus_name.get(bus_name)

    def menu_path(self, bus_name: str, item_path: str) -> str | None:
        is_obs_item = bus_name == OBS_BUS_NAME and item_path == "/StatusNotifierItem"
        return "/MenuBar" if is_obs_item else None

    def top_level_menu_items(self, _bus_name: str, _menu_path: str) -> list[tuple[int, str]]:
        return self.menu

    def click(self, bus_name: str, menu_path: str, item_id: int) -> None:
        self.clicks.append((bus_name, menu_path, item_id))


def test_clicks_show_in_the_tray_menu_of_the_obs_process() -> None:
    tray_bus = FakeTrayMenuBus()
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus) is True
    assert tray_bus.clicks == [(OBS_BUS_NAME, "/MenuBar", 19)]


def test_leaves_an_already_visible_window_alone() -> None:
    tray_bus = FakeTrayMenuBus(menu=[(19, "Hide"), (9, "Exit")])
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus) is False
    assert tray_bus.clicks == []


def test_without_an_obs_tray_item_nothing_is_clicked() -> None:
    # Without a tray host, OBS starts with its window shown, and a plain SIGINT closes it.
    tray_bus = FakeTrayMenuBus(items=[BROWSER_ITEM])
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus) is False
    assert tray_bus.clicks == []


def test_without_a_process_nothing_is_clicked() -> None:
    tray_bus = FakeTrayMenuBus()
    assert show_obs_window_from_tray(None, tray_bus) is False
    assert tray_bus.clicks == []


def test_a_german_menu_is_clicked_with_the_labels_from_the_locale_files() -> None:
    # The English labels alone left a translated OBS unclosable, and every later session audio-only.
    tray_bus = FakeTrayMenuBus(menu=GERMAN_OBS_MENU)
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus, ENGLISH_AND_GERMAN_LABELS) is True
    assert tray_bus.clicks == [(OBS_BUS_NAME, "/MenuBar", 19)]


def test_a_menu_with_two_show_items_is_not_clicked() -> None:
    tray_bus = FakeTrayMenuBus(menu=[(19, "Show"), (20, "Anzeigen"), (9, "Exit")])
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus, ENGLISH_AND_GERMAN_LABELS) is False
    assert tray_bus.clicks == []


def test_a_menu_with_a_hide_item_in_any_language_is_not_clicked() -> None:
    tray_bus = FakeTrayMenuBus(menu=[(19, "Verstecken"), (20, "Show"), (9, "Beenden")])
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus, ENGLISH_AND_GERMAN_LABELS) is False
    assert tray_bus.clicks == []


def test_with_only_the_english_labels_a_german_menu_is_not_clicked() -> None:
    tray_bus = FakeTrayMenuBus(menu=GERMAN_OBS_MENU)
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus, ENGLISH_TRAY_LABELS) is False
    assert tray_bus.clicks == []


def install_fake_obs_with_german_labels(prefix: Path) -> Path:
    """Lay out an OBS install as a distribution package does: bin/obs and share/obs/obs-studio/locale/*.ini."""
    obs_executable = prefix / "bin" / "obs"
    obs_executable.parent.mkdir(parents=True)
    obs_executable.write_text("#!/bin/sh\n", encoding="utf-8")
    obs_executable.chmod(0o700)
    locale_dir = prefix / "share" / "obs" / "obs-studio" / "locale"
    locale_dir.mkdir(parents=True)
    german_labels = 'Basic.SystemTray.Show="Anzeigen"\nBasic.SystemTray.Hide="Verstecken"\n'
    (locale_dir / "de-DE.ini").write_text(german_labels, encoding="utf-8")
    return obs_executable.parent


def test_closing_the_obs_unit_reads_the_labels_of_the_installed_obs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The labels have to reach the click on the real close path, not only when a test passes them in.
    monkeypatch.setenv("PATH", str(install_fake_obs_with_german_labels(tmp_path / "usr")))
    tray_bus = FakeTrayMenuBus(menu=GERMAN_OBS_MENU)
    clicked = show_obs_unit_window(read_main_pid=lambda _unit: OBS_PROCESS_ID, connect_tray_bus=lambda: tray_bus)
    assert clicked is True
    assert tray_bus.clicks == [(OBS_BUS_NAME, "/MenuBar", 19)]


def test_unrecognized_menu_labels_are_never_clicked() -> None:
    # Labels from no locale file read: clicking an unknown item could start a stream, so nothing is clicked.
    tray_bus = FakeTrayMenuBus(menu=[(19, "Afficher"), (14, "Démarrer le streaming")])
    assert show_obs_window_from_tray(OBS_PROCESS_ID, tray_bus) is False
    assert tray_bus.clicks == []


def test_item_address_with_and_without_an_object_path() -> None:
    assert parse_item_address(OBS_ITEM) == (OBS_BUS_NAME, "/StatusNotifierItem")
    assert parse_item_address(BROWSER_ITEM) == (":1.84", "/org/chromium/StatusNotifierItem/1")
    well_known_name = "org.kde.StatusNotifierItem-4242-1"
    assert parse_item_address(well_known_name) == (well_known_name, "/StatusNotifierItem")


def test_item_address_in_the_gnome_extension_form() -> None:
    # GNOME's AppIndicator extension lists items as "bus_name@/path" (2026-11-24).
    assert parse_item_address(":1.847@/StatusNotifierItem") == (":1.847", "/StatusNotifierItem")
    assert parse_item_address(":1.98@/org/ayatana/NotificationItem/tray") == (
        ":1.98",
        "/org/ayatana/NotificationItem/tray",
    )
