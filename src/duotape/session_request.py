"""The meeting title, handed from ``duotape start`` to the session in an owner-only file instead of its arguments.

Every local user can read a process's arguments, and the session's run for the whole meeting. The file lives in the
owner-only runtime folder; the session reads it once and deletes it.
"""

from __future__ import annotations

import json
import logging

from duotape.fs_utils import atomic_write_text
from duotape.runtime_paths import RuntimePaths

LOGGER = logging.getLogger(__name__)

TITLE_KEY = "title"


class SessionRequestError(RuntimeError):
    """Raised when the title cannot be left for the session; the message is shown to the user."""


def write_session_title(paths: RuntimePaths, title: str) -> None:
    """Leave the title for the session about to start, in an owner-only file.

    Raises
    ------
    SessionRequestError
        If the file cannot be written.
    """
    try:
        atomic_write_text(paths.session_request_file, json.dumps({TITLE_KEY: title}))
    except OSError as err:
        raise SessionRequestError(f"cannot hand the meeting title to the recording: {err}") from err


def remove_session_title(paths: RuntimePaths) -> None:
    """Delete a title no session will read, as when its unit could not start."""
    paths.session_request_file.unlink(missing_ok=True)


def take_session_title(paths: RuntimePaths) -> str | None:
    """Return the title left for this session, deleting its file; None when there is none or it cannot be read."""
    request_file = paths.session_request_file
    try:
        request_text = request_file.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as err:
        LOGGER.warning("cannot read the meeting title: %s", err)
        remove_session_title(paths)
        return None
    remove_session_title(paths)
    try:
        title = json.loads(request_text).get(TITLE_KEY)
    except (ValueError, AttributeError) as err:
        LOGGER.warning("cannot read the meeting title: %s", err)
        return None
    return title if isinstance(title, str) and title else None
