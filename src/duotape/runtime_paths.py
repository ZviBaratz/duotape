"""The per-login runtime folder where a running session keeps its state."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from duotape.fs_utils import ensure_private_dir

RUNTIME_SUBDIR_NAME = "duotape"
OBS_SUBDIR_NAME = "obs"
NO_RUNTIME_DIR_PROBLEM = "XDG_RUNTIME_DIR is not set; duotape needs a desktop login session"


class RuntimeDirError(RuntimeError):
    """Raised when the session has no ``XDG_RUNTIME_DIR``, so there is nowhere private to keep session state."""


@dataclass(frozen=True)
class RuntimePaths:
    """Every runtime file a session, the CLI and the OBS control script share.

    Attributes
    ----------
    root
        ``$XDG_RUNTIME_DIR/duotape``; owner-only, and wiped by the system at logout.
    """

    root: Path

    @property
    def status_file(self) -> Path:
        """The session status that the CLI, bars and the after-session step read."""
        return self.root / "status.json"

    @property
    def toggle_lock_file(self) -> Path:
        """The lock that serializes concurrent ``duotape toggle`` runs."""
        return self.root / "toggle.lock"

    @property
    def toggle_stamp_file(self) -> Path:
        """When the last toggle ran, for debouncing a double press."""
        return self.root / "toggle.stamp"

    @property
    def stop_request_file(self) -> Path:
        """Options for the coming stop, such as skipping the transcript."""
        return self.root / "stop-request.json"

    @property
    def launch_notice_id_file(self) -> Path:
        """The server's id of the last launch notice, so the next launch replaces it (``notify_replacing``)."""
        return self.root / "launch-notice-id"

    def levels_file(self, track: str) -> Path:
        """Return the file the audio recorder writes one track's per-second levels to."""
        return self.root / f"levels-{track}.log"

    def transcription_phase_file(self, pid: int) -> Path:
        """Return the file the transcription running as ``pid`` says its phase in (``transcription_phase.py``)."""
        return self.root / f"transcription-phase-{pid}.json"

    @property
    def transcription_turn_lock_file(self) -> Path:
        """The lock a transcription unit holds while it makes its transcript, so one is made at a time."""
        return self.root / "transcription-turn.lock"

    @property
    def obs_dir(self) -> Path:
        """The folder shared with the OBS control script."""
        return self.root / OBS_SUBDIR_NAME

    @property
    def session_request_file(self) -> Path:
        """The meeting title, left by ``duotape start`` for the session it starts (``session_request.py``)."""
        return self.root / "session-request.json"

    @property
    def obs_command_file(self) -> Path:
        """Commands from the supervisor to the OBS control script."""
        return self.obs_dir / "command.json"

    @property
    def obs_state_file(self) -> Path:
        """State reported by the OBS control script."""
        return self.obs_dir / "state.json"

    @property
    def obs_heartbeat_file(self) -> Path:
        """The supervisor's heartbeat, which the OBS control script checks before it keeps recording."""
        return self.obs_dir / "heartbeat"


def runtime_paths() -> RuntimePaths:
    """Return the runtime paths, creating the owner-only folders if needed.

    Returns
    -------
    RuntimePaths
        Paths under ``$XDG_RUNTIME_DIR/duotape``.

    Raises
    ------
    RuntimeDirError
        If ``XDG_RUNTIME_DIR`` is not set.
    """
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if not runtime_dir:
        raise RuntimeDirError(NO_RUNTIME_DIR_PROBLEM)
    paths = RuntimePaths(Path(runtime_dir) / RUNTIME_SUBDIR_NAME)
    ensure_private_dir(paths.root)
    ensure_private_dir(paths.obs_dir)
    return paths
