"""Listening for a Unix signal in GLib's main loop, the same way on every GLib duotape runs on.

GLib 2.88 names the Unix signal source ``GLibUnix.signal_add``, and PyGObject there warns that ``GLib.unix_signal_add``
is deprecated. GLib 2.80 to 2.86 already ship the GLibUnix namespace, but without ``signal_add`` (only
``signal_add_full``), and an older GLib has no GLibUnix at all: on both, ``GLib.unix_signal_add`` is current and does
not warn. So the call is chosen by whether ``GLibUnix.signal_add`` exists, never by whether the namespace loads.

PyGObject is imported only inside ``load_glib_unix``; the rest of the module runs without it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

GLIB_UNIX_NAMESPACE_VERSION = "2.0"
# The name GLib 2.88 gives the signal source in GLibUnix; GLib 2.80 to 2.86 lack it.
GLIB_UNIX_SIGNAL_ADD_NAME = "signal_add"


def load_glib_unix() -> Any | None:
    """Return PyGObject's GLibUnix namespace, or None when GLib is older than 2.80 or PyGObject is missing.

    Returns
    -------
    Any | None
        The GLibUnix namespace, which has ``signal_add`` only from GLib 2.88; None without the namespace.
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
    glib_unix_signal_add = getattr(glib_unix, GLIB_UNIX_SIGNAL_ADD_NAME, None)
    if glib_unix_signal_add is None:
        return glib.unix_signal_add(glib.PRIORITY_HIGH, signal_number, on_signal)
    return glib_unix_signal_add(glib.PRIORITY_HIGH, signal_number, on_signal)
