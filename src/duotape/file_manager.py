"""Open a folder in the desktop's file manager, outside the recording's own unit; also the xdg-open fallback.

A file manager that the session starts as its child sits in the session unit's cgroup, and is stopped with it when
the recording ends. Asked over D-Bus (``org.freedesktop.FileManager1``), the bus starts the file manager in a unit of
its own, and no process gets the folder's path in its arguments. Without that service, ``xdg-open`` runs in a systemd
scope of its own; its arguments then hold the path while it runs.
"""

from __future__ import annotations

import logging
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

from duotape.session_bus import connect, load_gio

LOGGER = logging.getLogger(__name__)

FILE_MANAGER_BUS_NAME = "org.freedesktop.FileManager1"
FILE_MANAGER_OBJECT_PATH = "/org/freedesktop/FileManager1"
SHOW_FOLDERS_METHOD = "ShowFolders"
# Long enough for the bus to start the file manager, as it does on the first call after login.
SHOW_FOLDERS_TIMEOUT_MS = 15_000
# No startup notification id: the file manager then raises its window as it would for a click in its own dock.
NO_STARTUP_ID = ""
XDG_OPEN = "xdg-open"
# systemd-run moves itself into a new scope, then runs the command there.
SCOPE_COMMAND = ("systemd-run", "--user", "--scope", "--quiet", "--")


def ignore_completion() -> None:
    """Do nothing; the default for callers that do not need to know when an open is done."""


def open_in_scope(
    target: Path,
    *,
    popen: Callable[..., Any] = subprocess.Popen,
    which: Callable[[str], str | None] = shutil.which,
) -> None:
    """Open ``target`` (a folder or a file) with ``xdg-open``, run in a systemd scope of its own.

    A recording's stop then leaves it be. It is not waited for. A missing ``xdg-open`` is logged, not raised: the
    menu item or button then does nothing.
    """
    if which(XDG_OPEN) is None:
        LOGGER.warning("cannot open %s: xdg-open is not installed", target)
        return
    command = [*SCOPE_COMMAND, XDG_OPEN, str(target)]
    try:
        popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError as err:
        LOGGER.warning("cannot open %s: %s", target, err)


def run_fallback_then_done(target: Path, open_in_scope: Callable[[Path], None], on_done: Callable[[], None]) -> None:
    """Run the fallback, then ``on_done``, which runs even when the fallback raises (the error goes on)."""
    try:
        open_in_scope(target)
    finally:
        on_done()


def open_folder(
    folder: Path,
    *,
    bus_address: str | None = None,
    open_in_scope: Callable[[Path], None] = open_in_scope,
    activation_token: str = NO_STARTUP_ID,
    on_done: Callable[[], None] = ignore_completion,
) -> None:
    """Show ``folder`` in the file manager over D-Bus; fall back to ``open_in_scope`` when that fails.

    The call does not block: its answer arrives in the default main context, which the supervisor's main loop serves.

    Parameters
    ----------
    folder
        The folder to show.
    bus_address
        A D-Bus address, as tests give for a private bus; None for the session bus.
    open_in_scope
        What opens the folder when no file manager answers over D-Bus.
    activation_token
        The startup id ``ShowFolders`` takes, so the file manager raises its window for the click that asked.
    on_done
        Called exactly once, after the file manager answered or the fallback ran.
    """
    modules = load_gio()
    if modules is None:
        run_fallback_then_done(folder, open_in_scope, on_done)
        return
    gio, glib = modules
    try:
        connection = connect(gio, bus_address)
    except glib.Error as err:
        LOGGER.warning("cannot reach the session bus to open %s: %s", folder, err.message)
        run_fallback_then_done(folder, open_in_scope, on_done)
        return

    def on_reply(source: Any, result: Any) -> None:
        try:
            source.call_finish(result)
        except glib.Error as err:
            LOGGER.info("no file manager answered over D-Bus (%s); using xdg-open", err.message)
            run_fallback_then_done(folder, open_in_scope, on_done)
        else:
            on_done()

    folder_uris = [folder.as_uri()]
    connection.call(
        FILE_MANAGER_BUS_NAME, FILE_MANAGER_OBJECT_PATH, FILE_MANAGER_BUS_NAME, SHOW_FOLDERS_METHOD,
        glib.Variant("(ass)", (folder_uris, activation_token)), None, gio.DBusCallFlags.NONE, SHOW_FOLDERS_TIMEOUT_MS,
        None, on_reply,
    )  # fmt: skip
