from __future__ import annotations

import copy
import errno
import json
import os
import shutil
import signal
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from duotape.config import CONFIG_ENV_VAR
from duotape.pipewire_graph import PipeWireGraph, parse_pw_dump
from duotape.runtime_paths import RuntimePaths
from fake_desktop_tools import trial_desktop, without_desktop_tools  # noqa: F401 (fixtures for every test module)
from private_bus import private_bus_address, service_dir  # noqa: F401 (fixtures for every test module)

FIXTURES_DIR = Path(__file__).parent / "fixtures"
TEST_HOME_PREFIX = "duotape-tests-home-"
# Where each variable points inside the private home folder the suite runs in (see ``pytest_configure``).
TEST_HOME_LOCATIONS = {
    "HOME": (),
    "XDG_CONFIG_HOME": (".config",),
    "XDG_DATA_HOME": (".local", "share"),
    "XDG_STATE_HOME": (".local", "state"),
}
# Variables the suite runs without: a developer's ``DUOTAPE_CONFIG`` would point every config read at their own file.
VARIABLES_UNSET_DURING_TESTS = (CONFIG_ENV_VAR,)
# The values the variables had before the run (None when unset), and the private home folder, for pytest_unconfigure.
_original_variables: dict[str, str | None] = {}
_test_home_folders: list[Path] = []


def pytest_configure(config: pytest.Config) -> None:
    """Point the home folder and the XDG base folders at a fresh private folder, and unset ``DUOTAPE_CONFIG``.

    This runs before any test module is imported, so no test reads or writes the real ones: ``user-dirs.dirs``, the
    config file, the recordings folder, whisper.cpp's files under the data folder. A fixture would come too late:
    ``test_doctor`` builds ``Settings`` at import. ``TMPDIR`` and ``PATH`` are left alone, so pytest's temporary folders
    and the tools on ``PATH`` stay where they are.

    Parameters
    ----------
    config
        pytest's configuration (unused).
    """
    test_home = Path(tempfile.mkdtemp(prefix=TEST_HOME_PREFIX))  # owner-only, as mkdtemp makes it
    _test_home_folders.append(test_home)
    for variable, parts in TEST_HOME_LOCATIONS.items():
        _original_variables[variable] = os.environ.get(variable)
        os.environ[variable] = str(test_home.joinpath(*parts))
    for variable in VARIABLES_UNSET_DURING_TESTS:
        _original_variables[variable] = os.environ.pop(variable, None)


def pytest_unconfigure(config: pytest.Config) -> None:
    """Give the variables their values from before the run back, and remove the private home folder.

    Parameters
    ----------
    config
        pytest's configuration (unused).
    """
    for variable, original_value in _original_variables.items():
        if original_value is None:
            os.environ.pop(variable, None)
        else:
            os.environ[variable] = original_value
    _original_variables.clear()
    for test_home in _test_home_folders:
        shutil.rmtree(test_home, ignore_errors=True)
    _test_home_folders.clear()


# The test's stand-in for ``$XDG_RUNTIME_DIR/duotape``, inside its temporary folder, and the mode it is made with.
RUNTIME_FOLDER_NAME = "runtime"
RUNTIME_FOLDER_MODE = 0o700


@pytest.fixture
def paths(tmp_path: Path) -> RuntimePaths:
    """A runtime folder of the test's own: made owner-only and empty, without its OBS folder (see ``runtime_obs_dir``).

    Parameters
    ----------
    tmp_path
        pytest's temporary folder for the test.

    Returns
    -------
    RuntimePaths
        The paths under ``tmp_path / RUNTIME_FOLDER_NAME``.
    """
    runtime_paths = RuntimePaths(tmp_path / RUNTIME_FOLDER_NAME)
    runtime_paths.root.mkdir(mode=RUNTIME_FOLDER_MODE)
    return runtime_paths


@pytest.fixture
def runtime_obs_dir(paths: RuntimePaths) -> Path:
    """The runtime folder's OBS folder, made with the default mode, as the local fixtures this replaced made it.

    A module whose tests need it names it in ``pytestmark``; tests whose runtime folder must stay empty leave it out.

    Parameters
    ----------
    paths
        The test's runtime folder.

    Returns
    -------
    Path
        ``paths.obs_dir``.
    """
    paths.obs_dir.mkdir()
    return paths.obs_dir


@pytest.fixture
def desktop_notifications(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Catch what would otherwise be sent to the real desktop through ``notify-send``."""
    sent_summaries: list[str] = []
    # main's own report before the dependencies exist, and the production dependencies' notifier.
    monkeypatch.setattr("duotape.cli.notify_once", lambda summary, *_rest: sent_summaries.append(summary))
    monkeypatch.setattr("duotape.cli_dependencies.notify_once", lambda summary, *_rest: sent_summaries.append(summary))
    return sent_summaries


class UnhandledStopSignalError(Exception):
    """Raised by the test's own SIGTERM handler: the code under test did not handle the stop signal itself."""


@pytest.fixture
def previous_stop_signal_handler() -> Iterator[Callable[[int, object], None]]:
    """Install a SIGTERM handler that fails the test rather than end pytest, and put the original one back after."""

    def previous_handler(_signal_number: int, _frame: object) -> None:
        raise UnhandledStopSignalError

    original_handler = signal.signal(signal.SIGTERM, previous_handler)
    yield previous_handler
    signal.signal(signal.SIGTERM, original_handler)


# Object ids in pw_dump_bluetooth_call.json.
HEADSET_DEVICE_ID = 200
CALL_APP_STREAM_ID = 210
CALL_APP_LINK_ID = 220
# Objects added to the laptop snapshot for a virtual microphone (see virtual_microphone_graph).
VIRTUAL_MICROPHONE_ID = 300
VIRTUAL_MICROPHONE_CALL_STREAM_ID = 301
VIRTUAL_MICROPHONE_CALL_LINK_ID = 302
VIRTUAL_MICROPHONE_NAME = "easyeffects_source"


def load_fixture_objects(name: str) -> list[dict]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture
def laptop_objects() -> list[dict]:
    return load_fixture_objects("pw_dump_laptop.json")


@pytest.fixture
def bluetooth_objects() -> list[dict]:
    return load_fixture_objects("pw_dump_bluetooth_call.json")


@pytest.fixture
def laptop_graph(laptop_objects: list[dict]) -> PipeWireGraph:
    return parse_pw_dump(laptop_objects)


@pytest.fixture
def bluetooth_graph(bluetooth_objects: list[dict]) -> PipeWireGraph:
    return parse_pw_dump(bluetooth_objects)


@pytest.fixture
def virtual_microphone_graph(laptop_objects: list[dict]) -> PipeWireGraph:
    """The laptop snapshot plus EasyEffects' processed microphone, as the system's microphone, with a call on it.

    Derived, not captured: creating a virtual source would change the audio setup of the machine the fixtures come
    from. The node is shaped like EasyEffects' ``easyeffects_source`` in the dump of such a setup:
    ``Audio/Source/Virtual``, and no device.
    """
    objects = copy.deepcopy(laptop_objects)
    objects += [
        {
            "id": VIRTUAL_MICROPHONE_ID,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "node.name": VIRTUAL_MICROPHONE_NAME,
                    "node.description": "Easy Effects Source",
                    "media.class": "Audio/Source/Virtual",
                }
            },
        },
        {
            "id": VIRTUAL_MICROPHONE_CALL_STREAM_ID,
            "type": "PipeWire:Interface:Node",
            "info": {
                "props": {
                    "node.name": "Meet input",
                    "media.class": "Stream/Input/Audio",
                    "application.name": "Meet",
                    "application.process.id": "5353",
                }
            },
        },
        {
            "id": VIRTUAL_MICROPHONE_CALL_LINK_ID,
            "type": "PipeWire:Interface:Link",
            "info": {"output-node-id": VIRTUAL_MICROPHONE_ID, "input-node-id": VIRTUAL_MICROPHONE_CALL_STREAM_ID},
        },
    ]
    for item in objects:
        if item.get("type") == "PipeWire:Interface:Metadata":
            for entry in item.get("metadata") or []:
                if entry.get("key") == "default.audio.source":
                    entry["value"] = {"name": VIRTUAL_MICROPHONE_NAME}
    return parse_pw_dump(objects)


@pytest.fixture
def bluetooth_music_mode_objects(bluetooth_objects: list[dict]) -> list[dict]:
    """The headset in music mode (A2DP) before the call, as WirePlumber 0.5 shows it.

    Its microphone and speaker nodes exist in both modes, and are still the system's defaults; no application
    captures from the microphone yet (the call app's stream and its link are left out).
    """
    objects = copy.deepcopy(bluetooth_objects)
    for item in objects:
        if item.get("id") == HEADSET_DEVICE_ID:
            item["info"]["params"]["Profile"] = [{"index": 1, "name": "a2dp-sink"}]
    return [item for item in objects if item.get("id") not in (CALL_APP_STREAM_ID, CALL_APP_LINK_ID)]


@pytest.fixture
def bluetooth_music_mode_graph(bluetooth_music_mode_objects: list[dict]) -> PipeWireGraph:
    return parse_pw_dump(bluetooth_music_mode_objects)


@pytest.fixture
def headset_idle_in_call_mode_graph(bluetooth_objects: list[dict]) -> PipeWireGraph:
    """The headset already in call mode, with nothing recording from its microphone yet.

    WirePlumber 0.4 shows a headset's microphone only in call mode, and a user can pick call mode by hand.
    """
    objects = [item for item in bluetooth_objects if item.get("id") not in (CALL_APP_STREAM_ID, CALL_APP_LINK_ID)]
    return parse_pw_dump(copy.deepcopy(objects))


@pytest.fixture
def headset_for_listening_graph(bluetooth_music_mode_objects: list[dict], laptop_graph: PipeWireGraph) -> PipeWireGraph:
    """The headset in music mode as the speaker, and the laptop microphone as the system's: listening on the headset,
    speaking into the laptop."""
    objects = copy.deepcopy(bluetooth_music_mode_objects)
    for item in objects:
        if item.get("type") == "PipeWire:Interface:Metadata":
            item["metadata"][1]["value"] = {"name": laptop_graph.default_source_name}
    return parse_pw_dump(objects)


# The permissions a FAT or exFAT drive shows every folder with, whatever mode it was created with.
FAT_DRIVE_DIR_MODE = 0o755


def act_like_a_fat_drive(monkeypatch: pytest.MonkeyPatch, inside: Path | None = None) -> None:
    """Make paths behave as on a FAT or exFAT drive: everywhere, or only inside one folder.

    chmod is refused, and a new folder gets the drive's permissions instead of the mode it was created with.
    """
    real_chmod = os.chmod
    real_mkdir = os.mkdir

    def is_on_the_drive(path: str | os.PathLike[str]) -> bool:
        return inside is None or Path(path).is_relative_to(inside)

    def refuse_chmod(path: str | os.PathLike[str], mode: int, **options: Any) -> None:
        if is_on_the_drive(path):
            raise PermissionError(errno.EPERM, "Operation not permitted", str(path))
        real_chmod(path, mode, **options)

    def mkdir_ignoring_the_mode(path: str | os.PathLike[str], mode: int = 0o777, **options: Any) -> None:
        real_mkdir(path, mode, **options)
        if is_on_the_drive(path):
            real_chmod(path, FAT_DRIVE_DIR_MODE)

    monkeypatch.setattr(os, "chmod", refuse_chmod)
    monkeypatch.setattr(os, "mkdir", mkdir_ignoring_the_mode)


@pytest.fixture
def job_files_cannot_be_deleted(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make every file refuse to be deleted, so a job file that stays behind is warned of.

    Parameters
    ----------
    monkeypatch
        Where ``Path.unlink`` is replaced for the test.
    """

    def refuse_to_delete(path: Path, missing_ok: bool = False) -> None:
        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(path))

    monkeypatch.setattr(Path, "unlink", refuse_to_delete)


def run_as_another_user(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make duotape take every existing file for someone else's, as if it ran under another user id."""
    another_user_id = os.getuid() + 1
    monkeypatch.setattr(os, "getuid", lambda: another_user_id)
