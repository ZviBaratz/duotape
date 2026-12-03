"""What duotape reads from WirePlumber, the session manager that switches a Bluetooth headset between its modes.

duotape records a headset's microphone without switching anything: WirePlumber puts the headset in call mode while
something records from its microphone, and back afterwards (``bluetooth.autoswitch-to-headset-profile``). From
WirePlumber 0.5.13 the headset's speaker node exists in both modes; before, the switch replaces the node whose monitor
carries the far side, so a recording that starts before the call can lose it.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable

WIREPLUMBER_VERSION_COMMAND = ("wireplumber", "--version")
AUTOSWITCH_SETTING = "bluetooth.autoswitch-to-headset-profile"
AUTOSWITCH_SETTING_COMMAND = ("wpctl", "settings", AUTOSWITCH_SETTING)
COMMAND_TIMEOUT_S = 5
# The first version whose headset speaker node survives the switch to call mode ("loopback sink nodes", 0.5.13 notes).
FAR_SIDE_SAFE_VERSION = (0, 5, 13)
# The first version with `wpctl settings`; 0.4 kept the autoswitch in its Lua configuration.
SETTINGS_COMMAND_VERSION = (0, 5, 0)
LINKED_VERSION_PATTERN = re.compile(r"Linked with libwireplumber (\d+)\.(\d+)\.(\d+)")
ANY_VERSION_PATTERN = re.compile(r"libwireplumber (\d+)\.(\d+)\.(\d+)")
SETTING_VALUE_PATTERN = re.compile(r"^Value:\s*(true|false)\s*$", re.MULTILINE)

WirePlumberVersion = tuple[int, int, int]
RunCommand = Callable[..., subprocess.CompletedProcess[str]]


def parse_wireplumber_version(output: str) -> WirePlumberVersion | None:
    """Return the version ``wireplumber --version`` printed, preferring the library it runs with.

    Parameters
    ----------
    output
        The command's output: the libwireplumber it was compiled with, and the one it is linked with.

    Returns
    -------
    WirePlumberVersion | None
        ``(major, minor, micro)``, or None when the output names no version.
    """
    version_match = LINKED_VERSION_PATTERN.search(output) or ANY_VERSION_PATTERN.search(output)
    if version_match is None:
        return None
    major, minor, micro = (int(part) for part in version_match.groups())
    return major, minor, micro


def parse_autoswitch_setting(output: str) -> bool | None:
    """Return the value ``wpctl settings <key>`` printed, or None when it printed none."""
    value_match = SETTING_VALUE_PATTERN.search(output)
    return None if value_match is None else value_match.group(1) == "true"


def format_version(version: WirePlumberVersion) -> str:
    """Return a version as WirePlumber writes it, e.g. ``0.5.13``."""
    return ".".join(str(part) for part in version)


def keeps_the_far_side_across_the_switch(version: WirePlumberVersion) -> bool:
    """Return whether this WirePlumber keeps a headset's speaker node when it switches the headset to call mode."""
    return version >= FAR_SIDE_SAFE_VERSION


def has_settings_command(version: WirePlumberVersion) -> bool:
    """Return whether this WirePlumber's settings can be read with ``wpctl settings``."""
    return version >= SETTINGS_COMMAND_VERSION


def far_side_risk_message(version: WirePlumberVersion) -> str:
    """Return the warning for a recording that makes this WirePlumber switch the headset that plays the far side.

    Parameters
    ----------
    version
        A WirePlumber older than 0.5.13.

    Returns
    -------
    str
        What can go wrong, and what to do about it.
    """
    installed_version = format_version(version)
    safe_version = format_version(FAR_SIDE_SAFE_VERSION)
    return (
        f"WirePlumber {installed_version} replaces a headset's speaker when it switches the headset to call mode, so "
        f"the other side may not be recorded: start the call before the recording, or use another microphone "
        f"(fixed in WirePlumber {safe_version})"
    )


def _read_command_output(command: tuple[str, ...], run: RunCommand) -> str | None:
    """Return a read-only command's output, or None when it is missing, fails or hangs."""
    try:
        finished = run(list(command), capture_output=True, text=True, timeout=COMMAND_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return finished.stdout if finished.returncode == 0 else None


def read_wireplumber_version(run: RunCommand = subprocess.run) -> WirePlumberVersion | None:
    """Return the installed WirePlumber's version, or None when it cannot be read."""
    output = _read_command_output(WIREPLUMBER_VERSION_COMMAND, run)
    return None if output is None else parse_wireplumber_version(output)


def read_autoswitch_setting(run: RunCommand = subprocess.run) -> bool | None:
    """Return whether WirePlumber switches a headset to call mode when its microphone is recorded, or None."""
    output = _read_command_output(AUTOSWITCH_SETTING_COMMAND, run)
    return None if output is None else parse_autoswitch_setting(output)
