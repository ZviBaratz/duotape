"""Listening for a Unix signal in GLib's main loop, the same way on every GLib duotape runs on.

GLib 2.80 moved its Unix signal source into the GLibUnix namespace, and PyGObject warns that the old
``GLib.unix_signal_add`` is deprecated wherever GLibUnix exists. An older GLib, such as Debian 12's 2.74, has only the
old name, so it stays the fallback.

PyGObject is imported only inside ``load_glib_unix``; the rest of the module runs without it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

GLIB_UNIX_NAMESPACE_VERSION = "2.0"


def load_glib_unix() -> Any | None:
    """Return PyGObject's GLibUnix namespace, or None when GLib is older than 2.80 or PyGObject is missing.

    Returns
    -------
    Any | None
        The GLibUnix namespace, whose ``signal_add`` replaces ``GLib.unix_signal_add``; None without it.
    """
    try:
        import gi

        gi.require_version("GLibUnix", GLIB_UNIX_NAMESPACE_VERSION)
        from gi.repository import GLibUnix
    except (ImportError, ValueError):
        return None
    return GLibUnix


def add_unix_signal_source(glib: Any, signal_number: int, on_signal: Callable[[], bool]) -> int:
    """Call ``on_signal`` from the main loop, at high priority, each time ``signal_number`` arrives.

    Parameters
    ----------
    glib
        PyGObject's GLib, as the caller imported it.
    signal_number
        The signal to listen for, such as ``signal.SIGTERM``.
    on_signal
        Called in the main loop for each signal; returns whether the source stays installed.

    Returns
    -------
    int
        The source's id, for ``GLib.source_remove``.
    """
    glib_unix = load_glib_unix()
    if glib_unix is None:
        return glib.unix_signal_add(glib.PRIORITY_HIGH, signal_number, on_signal)
    return glib_unix.signal_add(glib.PRIORITY_HIGH, signal_number, on_signal)
