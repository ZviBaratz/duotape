from __future__ import annotations

import stat
from pathlib import Path

import pytest

from duotape.runtime_paths import RuntimeDirError, runtime_paths


def test_runtime_paths_private_under_xdg_runtime_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    paths = runtime_paths()
    assert paths.root == tmp_path / "duotape"
    assert stat.S_IMODE(paths.root.stat().st_mode) == 0o700
    assert paths.obs_dir.is_dir()
    assert paths.obs_command_file.parent == paths.obs_dir
    assert paths.levels_file("me") == paths.root / "levels-me.log"
    assert paths.transcription_turn_lock_file == paths.root / "transcription-turn.lock"


def test_runtime_paths_require_runtime_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    with pytest.raises(RuntimeDirError):
        runtime_paths()
