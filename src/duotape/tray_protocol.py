"""The D-Bus names of the StatusNotifierItem and dbusmenu protocols, and three numbers the tray code shares.

The names are shared by the tray icon (``tray.py``), by the helper that finds OBS's tray item (``obs_tray_window.py``)
and by ``doctor``. The numbers are ``FIRST_EXPORT_NUMBER`` (the first bus name's suffix, which ``tray.py`` and
``resident_runtime.py`` use), ``MILLISECONDS_PER_SECOND`` (``tray.py`` and ``resident_runtime.py``) and
``ROOT_MENU_ID`` (the dbusmenu root item, which ``tray.py`` serves and ``obs_tray_window.py`` asks for). This module
holds constants only and imports no PyGObject, so those modules can be imported without it.
"""

from __future__ import annotations

SNI_INTERFACE = "org.kde.StatusNotifierItem"
SNI_OBJECT_PATH = "/StatusNotifierItem"
MENU_INTERFACE = "com.canonical.dbusmenu"
MENU_OBJECT_PATH = "/MenuBar"
WATCHER_BUS_NAME = "org.kde.StatusNotifierWatcher"
WATCHER_OBJECT_PATH = "/StatusNotifierWatcher"
WATCHER_TIMEOUT_MS = 3000
DBUSMENU_VERSION = 3
CLICKED_EVENT = "clicked"
# The bus name of an item is "<prefix>-<pid>-<n>", with n counting each export of that icon from 1.
SNI_BUS_NAME_PREFIX = "org.kde.StatusNotifierItem"
# The StatusNotifierItem ``Id`` of each icon, as a host tells apart the icons of one application.
SESSION_ITEM_ID = "duotape"
RESIDENT_ITEM_ID = "duotape-tray"
# The number the first export of a process's icon takes in its bus name.
FIRST_EXPORT_NUMBER = 1
MILLISECONDS_PER_SECOND = 1000
# The id of a dbusmenu's root item, the parent of the top-level items.
ROOT_MENU_ID = 0
