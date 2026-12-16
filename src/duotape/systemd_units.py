"""Transient systemd user units: the session, OBS, the transcription jobs, the listening copies and the catch-up."""

from __future__ import annotations

import enum
import logging
import signal
import subprocess
import time
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol

from duotape.folder_identity import FolderIdentity, read_folder_identity
from duotape.tool_versions import read_systemd_version, too_old_systemd_message

LOGGER = logging.getLogger(__name__)
SESSION_UNIT = "duotape-session"
# The ActiveState values systemd reports for a unit that is not inactive or failed.
ACTIVE_STATE = "active"
ACTIVATING_STATE = "activating"
DEACTIVATING_STATE = "deactivating"
RELOADING_STATE = "reloading"
# The ActiveState values of the session unit that mean a session owns the tray: the resident stays hidden meanwhile.
SESSION_PRESENT_STATES = (ACTIVATING_STATE, ACTIVE_STATE, DEACTIVATING_STATE)
# The resident's unit, and the ActiveState values that mean the resident is running (or on its way up).
TRAY_UNIT = "duotape-tray"
RESIDENT_RUNNING_STATES = (ACTIVATING_STATE, ACTIVE_STATE, RELOADING_STATE)
# The systemd target that is active for as long as the desktop session is; units that end with the login are part of it.
GRAPHICAL_SESSION_TARGET = "graphical-session.target"
# Crash restarts; a Quit and "no tray" exit cleanly and are not restarted.
TRAY_RESTART_DELAY_S = 2
TRAY_START_LIMIT_BURST = 3
TRAY_START_LIMIT_INTERVAL_S = 60
OBS_UNIT = "duotape-obs"
TRANSCRIBE_UNIT_PREFIX = "duotape-transcribe-"
LISTENING_COPY_UNIT_PREFIX = "duotape-listening-copy-"
# The transcription and the listening copy are background jobs; a call or the user's own work comes first.
BACKGROUND_JOB_NICENESS = 10
# The catch-up of missed work (``catch_up.py``). Its fixed name keeps two from running at once.
CATCH_UP_UNIT = "duotape-catch-up"
# How long the catch-up may run before systemd stops it, so a recordings folder on a network drive that hangs cannot
# hold it forever. A stopped catch-up ends where it is, its marks as they were: a job it was starting then may not
# start, and its job file may stay in the runtime folder, owner-only, until that folder is removed at logout.
CATCH_UP_RUNTIME_LIMIT_S = 300
# The desktop session variables a unit needs to show windows, notifications and a tray icon, and the variables that
# say where duotape's and OBS's config and data are, so a unit reads the same files as the command that started it.
# The systemd user manager does not always have them, so they are passed explicitly.
PASSTHROUGH_ENV = (
    "WAYLAND_DISPLAY",
    "DISPLAY",
    "XAUTHORITY",
    "XDG_CURRENT_DESKTOP",
    "XDG_SESSION_TYPE",
    "DBUS_SESSION_BUS_ADDRESS",
    "PATH",
    "DUOTAPE_CONFIG",
    "XDG_CONFIG_HOME",
    "XDG_DATA_HOME",
)
# How long systemd lets the supervisor's stop sequence run before killing it. It must cover the sum of the steps' own
# timeouts (OBS's stop and exit, two waits for the recorder, the audio check), which a test keeps true. A long timeout
# costs nothing: ffmpeg stops on the unit's first signal, and OBS stops itself once the heartbeat goes stale.
SESSION_STOP_TIMEOUT_S = 120
SYSTEMCTL_TIMEOUT_S = 15
# How every command to the user's own systemd manager begins.
SYSTEMCTL_USER_ARGV_PREFIX = ("systemctl", "--user")
# How long each manager is given to say whether it is stopping. It is asked between "Saved" and the start of the
# jobs, so a bus that does not answer must not hold them up for long; a manager that does not answer in time counts
# as not stopping there. A job stopped by a signal asks too, within the seconds a power-off leaves it.
MANAGER_STATE_TIMEOUT_S = 3
# Every unit creates its files owner-only. A unit's first process is started by the systemd user manager, so it does
# not inherit the umask duotape sets for itself; OBS, which is not duotape's code, relies on this property alone.
PRIVATE_UMASK_PROPERTY = "UMask=0077"
LOADED_STATE = "loaded"
# The LoadState systemd reports for a unit it does not hold: never started, or unloaded once nothing ran in it.
NOT_FOUND_STATE = "not-found"
# systemd-run before 254 rejects this option, which every unit is started with.
EXPAND_ENVIRONMENT_OPTION = "--expand-environment"
# What ``systemctl is-system-running`` prints while a manager heads for its end: the system manager's power-off or
# reboot, or the user manager's exit.target once the user's last login ends.
MANAGER_STOPPING_STATE = "stopping"
# What ``systemctl is-system-running`` prints when it says nothing of a stop, as no answer does: nothing at all,
# ``unknown`` (the manager cannot tell its own state) or ``offline`` (the manager is not running).
UNANSWERED_MANAGER_STATES = frozenset({"", "unknown", "offline"})
# Asked of the user manager, then of the system manager. The user manager answers over its own socket, without the
# system bus, which a power-off may have stopped already.
MANAGER_STATE_COMMANDS = (
    (*SYSTEMCTL_USER_ARGV_PREFIX, "is-system-running"),
    ("systemctl", "is-system-running"),
)


class ManagerStopState(enum.Enum):
    """Whether a systemd manager is stopping, as the system manager and the user manager say it."""

    # One of them says it stops: a power-off or a reboot, or the end of the user's last login.
    STOPPING = "stopping"
    # Both answered, and neither stops.
    NOT_STOPPING = "not stopping"
    # Neither says it stops, but one did not answer, or did not know.
    CANNOT_TELL = "cannot tell"


class UnitError(RuntimeError):
    """Raised when systemd refuses to start or stop a unit."""


class SystemctlMissingError(UnitError):
    """Raised when ``systemctl`` or ``systemd-run`` is not installed, so no unit can be running either."""


def _quote_unit_argument(argument: str) -> str:
    """Quote an argument for a unit's command line when it contains whitespace."""
    return f'"{argument}"' if any(character.isspace() for character in argument) else argument


def session_properties(launcher: Path) -> list[str]:
    """Return the session unit's properties.

    Every stop is a SIGINT to every process in the unit at once: ffmpeg finishes its file and the supervisor runs its
    stop sequence. ``ExecStopPost`` then reports a crash, even if the supervisor died.

    The unit is part of the desktop session: a logout, or a crash of the desktop, stops the graphical session target,
    which stops the recording the same way, with SIGINT, so it saves. Neither line requires the target, so a recording
    started where it is not active (an SSH login, a TTY) starts as before.
    """
    return [
        f"PartOf={GRAPHICAL_SESSION_TARGET}",
        f"After={GRAPHICAL_SESSION_TARGET}",
        "KillMode=control-group",
        "KillSignal=SIGINT",
        f"TimeoutStopSec={SESSION_STOP_TIMEOUT_S}",
        f"ExecStopPost={_quote_unit_argument(str(launcher))} _after-session",
    ]


def tray_unit_properties() -> list[str]:
    """Return the resident's unit properties.

    It ends with the login it was started in (so it never hands a stale ``XAUTHORITY`` to a recording) and restarts
    after a crash, at most ``TRAY_START_LIMIT_BURST`` starts in ``TRAY_START_LIMIT_INTERVAL_S`` seconds.
    """
    return [
        f"PartOf={GRAPHICAL_SESSION_TARGET}",
        f"After={GRAPHICAL_SESSION_TARGET}",
        "Restart=on-failure",
        f"RestartSec={TRAY_RESTART_DELAY_S}",
        f"StartLimitBurst={TRAY_START_LIMIT_BURST}",
        f"StartLimitIntervalSec={TRAY_START_LIMIT_INTERVAL_S}",
    ]


def catch_up_unit_properties() -> list[str]:
    """Return the catch-up's unit properties: a background job's priority, and its time limit."""
    return [f"Nice={BACKGROUND_JOB_NICENESS}", f"RuntimeMaxSec={CATCH_UP_RUNTIME_LIMIT_S}"]


def build_systemd_run_command(
    unit: str,
    command: Sequence[str],
    *,
    properties: Sequence[str],
    environment: Mapping[str, str],
    description: str,
) -> list[str]:
    """Build the ``systemd-run --user`` argv that starts a transient unit.

    Parameters
    ----------
    unit
        The unit name (without ``.service``).
    command
        The command the unit runs.
    properties
        ``KEY=VALUE`` unit properties, added to the owner-only umask every unit gets.
    environment
        The caller's environment; the ``PASSTHROUGH_ENV`` variables set in it, and not empty, are passed on.
    description
        The unit's description, shown by ``systemctl`` and the journal.

    Returns
    -------
    list[str]
        The argv.
    """
    unit_properties = [PRIVATE_UMASK_PROPERTY, *properties]
    property_arguments = [argument for unit_property in unit_properties for argument in ("-p", unit_property)]
    # An empty value is not passed on: OBS takes an empty XDG_CONFIG_HOME as a folder named "".
    environment_arguments = [
        f"--setenv={name}={environment[name]}" for name in PASSTHROUGH_ENV if environment.get(name)
    ]
    return [
        "systemd-run", "--user", f"--unit={unit}", "--collect", "--quiet",
        # Arguments reach the unit as typed: no $VARIABLE expansion (a meeting title may contain a "$").
        f"{EXPAND_ENVIRONMENT_OPTION}=no", f"--description={description}",
        *property_arguments, *environment_arguments, "--", *command,
    ]  # fmt: skip


def _run_systemctl(
    arguments: Sequence[str], timeout_s: float = SYSTEMCTL_TIMEOUT_S
) -> subprocess.CompletedProcess[str]:
    """Run ``systemctl`` or ``systemd-run`` and return how it ended.

    Parameters
    ----------
    arguments
        The program and its arguments.
    timeout_s
        How long the program is given to answer.

    Raises
    ------
    SystemctlMissingError
        If the program is not installed.
    UnitError
        If the program does not answer within ``timeout_s``. The message names the
        program only: the whole command line is long, and can name a job file and every variable passed on.
    """
    program = arguments[0]
    try:
        return subprocess.run(list(arguments), capture_output=True, text=True, timeout=timeout_s)
    except FileNotFoundError as err:
        raise SystemctlMissingError(f"{program} is not installed") from err
    except subprocess.TimeoutExpired as err:
        LOGGER.warning("%s did not answer within %s s", " ".join(arguments), timeout_s)
        raise UnitError(f"{program} did not answer within {timeout_s} s") from err


class UnitStarter(Protocol):
    """What starts a transient user unit (``start_transient_unit``); tests pass a stand-in."""

    def __call__(
        self,
        unit: str,
        command: Sequence[str],
        *,
        properties: Sequence[str],
        environment: Mapping[str, str],
        description: str,
    ) -> None:
        """Start ``unit`` running ``command``; raise ``UnitError`` when systemd refuses it."""


def start_transient_unit(
    unit: str,
    command: Sequence[str],
    *,
    properties: Sequence[str],
    environment: Mapping[str, str],
    description: str,
    read_systemd_version: Callable[[], int | None] = read_systemd_version,
) -> None:
    """Start a transient user unit (the other parameters as for ``build_systemd_run_command``).

    Parameters
    ----------
    read_systemd_version
        Names the installed systemd when it is too old for duotape; tests pass a stand-in.

    Raises
    ------
    UnitError
        If systemd refuses, e.g. because a unit of that name is still running or systemd is too old.
    """
    run_command = build_systemd_run_command(
        unit, command, properties=properties, environment=environment, description=description
    )
    try:
        completed = _run_systemctl(run_command)
    except UnitError as err:
        # Its message names the program alone; say which unit it was starting.
        raise UnitError(f"could not start {unit}: {err}") from err
    if completed.returncode == 0:
        return
    refusal = completed.stderr.strip()
    if EXPAND_ENVIRONMENT_OPTION in refusal:
        refusal = too_old_systemd_message(read_systemd_version())
    raise UnitError(f"could not start {unit}: {refusal}")


def show_unit_property_command(unit: str, property_name: str) -> list[str]:
    """Build the ``systemctl --user show`` argv that prints one property of a unit's service, its value alone.

    Parameters
    ----------
    unit
        The unit name (without ``.service``).
    property_name
        The property to print, such as ``ActiveState``.

    Returns
    -------
    list[str]
        The argv.
    """
    return [*SYSTEMCTL_USER_ARGV_PREFIX, "show", f"--property={property_name}", "--value", f"{unit}.service"]


def unit_active_state(unit: str) -> str:
    """Return a unit's ``ActiveState``: ``active``, ``activating``, ``deactivating``, ``inactive`` or ``failed``."""
    completed = _run_systemctl(show_unit_property_command(unit, "ActiveState"))
    return completed.stdout.strip() or "inactive"


def unit_invocation_id(unit: str) -> str | None:
    """Return the ``InvocationID`` of a unit's current run, which names that one recording; None when it has none.

    A new run of the same unit has a new ID, so an ID read earlier no longer matches once the run has ended.
    """
    completed = _run_systemctl(show_unit_property_command(unit, "InvocationID"))
    return completed.stdout.strip() or None


def is_unit_loaded(unit: str) -> bool:
    """Return whether systemd still holds a unit: running, stopping, or failed with processes left in it.

    A unit started with ``--collect`` is unloaded once it has stopped and nothing runs in it, which frees its name.
    """
    completed = _run_systemctl(show_unit_property_command(unit, "LoadState"))
    return completed.stdout.strip() == LOADED_STATE


def is_unit_gone(unit: str) -> bool:
    """Return whether systemd says plainly that it no longer holds a unit; only an answer it gave counts.

    A unit started with ``--collect`` is unloaded once it has stopped and nothing runs in it. Unlike
    ``is_unit_loaded``, a systemctl that fails (the bus or the manager is gone) never reads as an answer: it raises.

    Parameters
    ----------
    unit
        The unit name (without ``.service``).

    Returns
    -------
    bool
        True only when systemctl succeeds and the unit's LoadState is ``not-found``; False for any other LoadState.

    Raises
    ------
    UnitError
        If systemctl exits with an error, cannot be run, or does not answer in time.
    """
    completed = _run_systemctl(show_unit_property_command(unit, "LoadState"))
    if completed.returncode != 0:
        raise UnitError(f"could not ask whether {unit} is gone: {completed.stderr.strip()}")
    return completed.stdout.strip() == NOT_FOUND_STATE


def job_unit_name(
    prefix: str,
    folder: Path,
    *,
    wall_clock: Callable[[], float] = time.time,
    read_identity: Callable[[Path], FolderIdentity] = read_folder_identity,
) -> str:
    """Return the name of a background job's unit, after the meeting folder it works on.

    systemd refuses a second unit of a name while the first is loaded, so one folder never has two jobs of a kind
    running at once, whoever starts them. The name holds the folder's device, inode and inode generation numbers,
    in hex (``folder_identity.py``): they stay the same when the folder is renamed on its drive, and say nothing of
    the meeting's title or time. The generation keeps a folder made in the place of a deleted one, which ext4 and
    XFS give the same inode number at once, from being taken for it. A filesystem that does not tell its generation
    (tmpfs, FAT, overlayfs, NFS, many FUSE filesystems) gets the device and inode only, so there such a folder can
    still be taken for the deleted one (``is_refused_unit_running``).

    Parameters
    ----------
    prefix
        The job's unit prefix, such as ``TRANSCRIBE_UNIT_PREFIX``.
    folder
        The meeting folder the job works on.
    wall_clock
        The time in seconds; names the unit when the folder cannot be looked at.
    read_identity
        Tells which folder the path names; tests pass a stand-in.

    Returns
    -------
    str
        ``<prefix><device>-<inode>-<generation>``, or ``<prefix><device>-<inode>`` without a generation, or
        ``<prefix><seconds since the epoch>`` when the folder cannot be looked at: that last name does not keep a
        second job of the folder from starting.
    """
    try:
        identity = read_identity(folder)
    except OSError as err:
        # The error's own text would name the folder, which holds the meeting's title.
        LOGGER.warning(
            "cannot name the job's unit after its meeting folder (%s); naming it after the time", err.strerror
        )
        return f"{prefix}{int(wall_clock())}"
    folder_name_part = f"{identity.device:x}-{identity.inode:x}"
    if identity.generation is None:
        return f"{prefix}{folder_name_part}"
    return f"{prefix}{folder_name_part}-{identity.generation:x}"


def is_refused_unit_running(unit: str, is_unit_loaded: Callable[[str], bool] = is_unit_loaded) -> bool:
    """Return whether a unit that systemd just refused to start is loaded, so the job it was to run already runs.

    A job's unit is named after its meeting folder (``job_unit_name``), so a loaded unit of that name is the same job,
    started earlier or elsewhere. On a filesystem that does not tell its inode generation (tmpfs, FAT, overlayfs, NFS,
    many FUSE filesystems), it can also be the job of a deleted folder whose inode number this one got. tmpfs and FAT
    rarely give an inode number again at once; overlayfs and NFS over ext4 or XFS do, as those do. A lookup that
    fails counts as not loaded, so the refusal stands.

    Parameters
    ----------
    unit
        The unit systemd refused to start.
    is_unit_loaded
        Whether systemd holds a unit; tests pass a stand-in.
    """
    try:
        return is_unit_loaded(unit)
    except UnitError as err:
        LOGGER.warning("cannot tell whether %s is already running: %s", unit, err)
        return False


def read_manager_stop_state() -> ManagerStopState:
    """Return whether the system's or the user's systemd manager is stopping, or that it cannot be told.

    ``systemctl --user is-system-running`` prints ``stopping`` while the user manager heads for ``exit.target``, as
    the user's last login ends, and ``systemctl is-system-running`` prints it while the system manager powers off or
    reboots. The printed state is read, not the exit code, which is non-zero for ``degraded`` too. The user manager is
    asked first, and the first ``stopping`` settles it. A manager that cannot be asked (no ``systemctl``, no answer
    within ``MANAGER_STATE_TIMEOUT_S``), or that prints ``unknown``, ``offline`` or nothing, has not answered.

    Returns
    -------
    ManagerStopState
        STOPPING when either manager says it stops; NOT_STOPPING when both answered and neither does; CANNOT_TELL
        otherwise.
    """
    has_unanswered_manager = False
    for state_command in MANAGER_STATE_COMMANDS:
        try:
            completed = _run_systemctl(state_command, timeout_s=MANAGER_STATE_TIMEOUT_S)
        except (UnitError, OSError) as err:
            LOGGER.warning("cannot tell whether a systemd manager is stopping: %s", err)
            has_unanswered_manager = True
            continue
        manager_state = completed.stdout.strip()
        if manager_state == MANAGER_STOPPING_STATE:
            return ManagerStopState.STOPPING
        if manager_state in UNANSWERED_MANAGER_STATES:
            has_unanswered_manager = True
    if has_unanswered_manager:
        return ManagerStopState.CANNOT_TELL
    return ManagerStopState.NOT_STOPPING


def is_shutting_down() -> bool:
    """Return whether the system's or the user's systemd manager is stopping, so a job started now would be killed.

    A manager that cannot be asked counts as not stopping, so the jobs start as they always did
    (``read_manager_stop_state`` says more).

    Returns
    -------
    bool
        True when either manager says it is stopping.
    """
    return read_manager_stop_state() is ManagerStopState.STOPPING


def parse_main_pid(systemctl_output: str) -> int | None:
    """Parse ``systemctl show --property=MainPID --value``; None when the unit has no main process (``0``)."""
    try:
        main_pid = int(systemctl_output.strip())
    except ValueError:
        return None
    return main_pid or None


def unit_main_pid(unit: str) -> int | None:
    """Return the process ID of a unit's main process, or None when it is not running."""
    completed = _run_systemctl(show_unit_property_command(unit, "MainPID"))
    return parse_main_pid(completed.stdout)


def stop_unit_command(unit: str, *, wait: bool) -> list[str]:
    """Build the ``systemctl --user stop`` argv; without ``wait`` it returns as soon as the stop is queued."""
    no_block = [] if wait else ["--no-block"]
    return [*SYSTEMCTL_USER_ARGV_PREFIX, "stop", *no_block, unit]


def signal_unit_command(unit: str, signal_to_send: signal.Signals) -> list[str]:
    """Build the ``systemctl --user kill`` argv that sends a signal to every process of a unit."""
    return [*SYSTEMCTL_USER_ARGV_PREFIX, "kill", f"--signal={signal_to_send.name}", unit]


def signal_unit(unit: str, signal_to_send: signal.Signals) -> None:
    """Send a signal to every process of a unit, as its stop sends its kill signal, but whether or not it stops.

    Raises
    ------
    UnitError
        If systemd refuses, e.g. because nothing runs in the unit any more.
    """
    completed = _run_systemctl(signal_unit_command(unit, signal_to_send))
    if completed.returncode != 0:
        raise UnitError(f"could not signal {unit}: {completed.stderr.strip()}")


def stop_unit(unit: str, *, wait: bool) -> None:
    """Stop a unit.

    Raises
    ------
    UnitError
        If systemd refuses.
    """
    completed = _run_systemctl(stop_unit_command(unit, wait=wait))
    if completed.returncode != 0:
        raise UnitError(f"could not stop {unit}: {completed.stderr.strip()}")
