"""Markers for tests that need ffmpeg, PyGObject, dpkg-deb or dbus-daemon: they skip where it is missing, not fail.

CI installs ffmpeg and PyGObject on every distribution it tests. Its Python 3.11 job has neither, since
``actions/setup-python``'s interpreter cannot see the system's PyGObject. dpkg-deb is there on Debian and Ubuntu.
"""

from __future__ import annotations

import importlib.util
import shutil

import pytest

needs_ffmpeg = pytest.mark.skipif(
    shutil.which("ffmpeg") is None or shutil.which("ffprobe") is None, reason="ffmpeg is not installed"
)
needs_gi = pytest.mark.skipif(importlib.util.find_spec("gi") is None, reason="PyGObject (gi) is not installed")
needs_dpkg_deb = pytest.mark.skipif(shutil.which("dpkg-deb") is None, reason="dpkg-deb is not installed")
needs_dbus_daemon = pytest.mark.skipif(shutil.which("dbus-daemon") is None, reason="dbus-daemon is not installed")
