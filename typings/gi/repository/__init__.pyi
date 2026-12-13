# Hand-written stubs for the gi.repository modules duotape imports. PyGObject builds them at run time from GObject
# introspection data, so a type checker cannot see them: each one stands for a module whose every name is Any. They
# are names here rather than one stub file each, so that a type checker does not look for each module's source,
# which does not exist. Only type checkers read these files.
# ruff: noqa: N812  (the names are PyGObject's own module names)
from gi.repository import _introspected as GLib
from gi.repository import _introspected as GLibUnix
from gi.repository import _introspected as Gio
from gi.repository import _introspected as Notify

__all__ = ["GLib", "GLibUnix", "Gio", "Notify"]
