"""The files duotape ships beside its code, found inside the package so an installed wheel has them too."""

from __future__ import annotations

from pathlib import Path

import pytest

import duotape
from duotape.config import Settings
from duotape.package_data import (
    DESKTOP_ENTRY_TEMPLATE,
    GNOME_SHORTCUT_SCRIPT,
    ICON_APP,
    ICON_IDLE,
    ICON_NAMES,
    ICON_RECORDING,
    ICON_RECORDING_WARNING,
    ICON_WARNING,
    ICON_WORKING,
    ICONS_DIR,
    OBS_CONTROL_SCRIPT,
    PACKAGE_DATA_DIR,
    icon_file,
)
from duotape.runtime_paths import RuntimePaths
from duotape.session_runtime import production_dependencies
from duotape.tray_protocol import SESSION_ITEM_ID
from system_requirements import needs_gi

PACKAGE_DIR = Path(duotape.__file__).resolve().parent


def test_the_data_folder_is_inside_the_package() -> None:
    assert PACKAGE_DATA_DIR == PACKAGE_DIR / "data"


@pytest.mark.parametrize("packaged_file", [DESKTOP_ENTRY_TEMPLATE, GNOME_SHORTCUT_SCRIPT, OBS_CONTROL_SCRIPT])
def test_each_packaged_file_is_in_the_data_folder(packaged_file: Path) -> None:
    assert packaged_file.is_file()
    assert PACKAGE_DATA_DIR in packaged_file.parents


def test_every_icon_the_code_names_is_shipped() -> None:
    icon_names_in_use = {
        ICON_APP,
        ICON_IDLE,
        ICON_RECORDING,
        ICON_RECORDING_WARNING,
        ICON_WARNING,
        ICON_WORKING,
    }
    assert icon_names_in_use <= set(ICON_NAMES)
    for icon_name in ICON_NAMES:
        assert icon_file(icon_name).is_file()
        assert icon_file(icon_name).parent == ICONS_DIR


@needs_gi
def test_the_tray_takes_its_icons_from_the_package(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # They were looked up beside the launcher (<launcher>/../../desktop/icons), which an installed package lacks.
    tray_icon_folders: list[Path] = []
    tray_keywords: list[dict] = []

    def record_tray(icon_dir: Path, **keywords: object) -> None:
        tray_icon_folders.append(icon_dir)
        tray_keywords.append(keywords)

    monkeypatch.setattr("duotape.tray.TrayIcon", record_tray)
    monkeypatch.setattr("duotape.notifications.Notifier", lambda: None)
    elsewhere_launcher = tmp_path / "venv" / "bin" / "duotape"
    dependencies = production_dependencies(Settings(), RuntimePaths(tmp_path / "run"), elsewhere_launcher)
    dependencies.make_tray(lambda _item: None, lambda: None, lambda: None)
    assert tray_icon_folders == [ICONS_DIR]
    # KDE remembers "hidden" per Id, so the session's icon must keep the session's Id.
    assert tray_keywords[0]["item_id"] == SESSION_ITEM_ID
