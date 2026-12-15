"""Fakes for the supervisor's dependencies; each records what it was asked to do in a shared event list."""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from duotape.audio_recorder import AudioRecordingPlan
from duotape.button_notice import ButtonNotice, NoticeButton
from duotape.cli_dependencies import CliDependencies
from duotape.config import Settings
from duotape.discard import NOT_THAT_RECORDING_ANSWER
from duotape.due_work import DueKind, DueMark
from duotape.listening_copy_job import ListeningCopyJob
from duotape.notifications import OneOffNotifier
from duotape.obs_backend import ObsScriptState, ObsUnavailableError
from duotape.package_data import ICON_RECORDING
from duotape.pipewire_graph import PipeWireGraph
from duotape.runtime_paths import RuntimePaths
from duotape.session_dependencies import SessionDependencies
from duotape.systemd_units import ManagerStopState, UnitError, UnitStarter
from duotape.tray_menu import FIRST_WARNING_ITEM_ID, MenuItem

FIXED_NOW = datetime(2026, 11, 24, 15, 0)
# The server's id of any notification the fake notifier has shown.
FAKE_NOTIFICATION_ID = 4242
# The launcher tests hand to the code under test; the stand-ins built by ``make_cli_dependencies`` report it, and the
# other values below, unless a test says otherwise.
FAKE_LAUNCHER = Path("/opt/duotape/bin/duotape")
INERT_UNIT_STATE = "inactive"
INERT_WALL_CLOCK_S = 0.0
TRAY_INTRODUCED_MARKER_NAME = "tray-introduced"


class FakeClock:
    """A monotonic clock that only moves when something sleeps."""

    def __init__(self) -> None:
        self.now_s = 0.0
        self.sleep_count = 0

    def monotonic(self) -> float:
        return self.now_s

    def sleep(self, seconds: float) -> None:
        self.sleep_count += 1
        self.now_s += seconds


FAKE_RECORDER_LOG_TAIL = "pulse: No such device"


class FakeRecorder:
    def __init__(
        self,
        events: list[str],
        plan: AudioRecordingPlan,
        log_file: Path,
        clock: FakeClock,
        exit_delay_s: float,
        *,
        survives_start: bool = True,
    ) -> None:
        self.events = events
        self.plan = plan
        self.log_file = log_file
        self.clock = clock
        self.exit_delay_s = exit_delay_s
        self.survives_start = survives_start
        self.alive = False
        self.exits_at_s: float | None = None
        self.exit_code = 255  # what ffmpeg returns after finishing its file on SIGINT
        self.pid = 5151

    def start(self) -> None:
        self.events.append("recorder.start")
        self.log_file.touch()  # the real recorder opens its log before it launches ffmpeg
        if not self.survives_start:  # like an ffmpeg that cannot open its device: it exits before writing anything
            self.exit_code = 1
            return
        self.alive = True
        self.plan.output_file.write_bytes(b"flac")

    def log_tail(self) -> str:
        return "" if self.survives_start else FAKE_RECORDER_LOG_TAIL

    def is_alive(self) -> bool:
        if self.exits_at_s is not None and self.clock.now_s >= self.exits_at_s:
            self.alive = False
        return self.alive

    @property
    def returncode(self) -> int | None:
        return None if self.is_alive() else self.exit_code

    def interrupt(self) -> None:
        self.events.append("recorder.interrupt")
        self.exits_at_s = self.clock.now_s + self.exit_delay_s
        self.is_alive()

    def wait(self, timeout_s: float) -> int | None:
        raise AssertionError("the supervisor must not block in recorder.wait(); it polls through its sleep")

    def kill(self) -> None:
        self.events.append("recorder.kill")
        self.alive = False


class FakeObs:
    def __init__(
        self,
        events: list[str],
        recording_file: Path,
        sleep: Callable[[float], None],
        *,
        fail_with: str = "",
        leftover_closes: bool = True,
    ) -> None:
        self.events = events
        # The sleep the supervisor gave the backend for its waits; a test calls it to model one poll of OBS.
        self.sleep = sleep
        self.recording_file = recording_file
        self.fail_with = fail_with
        self.leftover_closes = leftover_closes
        self.state: ObsScriptState | None = None
        # Whether nothing runs in duotape's OBS unit any more; a test sets it to play an OBS that exited after the start
        # gave it up.
        self.has_left_its_unit = False

    def close_leftover(self) -> bool:
        self.events.append("obs.close_leftover")
        return self.leftover_closes

    def launch(self) -> None:
        self.events.append("obs.launch")
        if self.fail_with:
            raise ObsUnavailableError(self.fail_with)

    def wait_until_ready(self) -> None:
        self.events.append("obs.ready")

    def start_recording(self, desktop_device: str, mic_device: str) -> None:
        self.events.append(f"obs.start:{desktop_device}|{mic_device}")
        written_at = int(FIXED_NOW.timestamp())
        self.state = ObsScriptState(True, 1, True, True, "", "", written_at)

    def write_heartbeat(self) -> None:
        self.events.append("obs.heartbeat")

    def read_state(self) -> ObsScriptState | None:
        return self.state

    def stop_recording(self) -> Path | None:
        self.events.append("obs.stop")
        self.recording_file.write_bytes(b"mp4")
        return self.recording_file

    def shutdown(self) -> bool:
        self.events.append("obs.shutdown")
        return True

    def has_obs_left_its_unit(self) -> bool:
        return self.has_left_its_unit


class FakeNotifier:
    def __init__(self, events: list[str], *, can_show_buttons: bool = True) -> None:
        self.events = events
        self._can_show_buttons = can_show_buttons
        self.shown: list[dict] = []
        # What is still on screen: a shown notification stays until it is closed, and a later one with its key
        # replaces it.
        self.showing: dict[str, dict] = {}

    def show(self, key: str, summary: str, body: str, **options: object) -> None:
        self.events.append(f"notify:{key}:{summary}")
        notification = {"key": key, "summary": summary, "body": body, **options}
        self.shown.append(notification)
        self.showing[key] = notification

    def can_show_buttons(self) -> bool:
        """Return whether this fake server shows buttons (set at construction)."""
        return self._can_show_buttons

    def notification_id(self, key: str) -> int:
        """Return ``FAKE_NOTIFICATION_ID`` for a key that has been shown, and 0 for any other."""
        return FAKE_NOTIFICATION_ID if any(shown["key"] == key for shown in self.shown) else 0

    def close(self, key: str) -> None:
        self.events.append(f"notify.close:{key}")
        self.showing.pop(key, None)


class FakeTray:
    def __init__(
        self,
        events: list[str],
        on_menu_item: Callable[[int], None],
        on_host_lost: Callable[[], None],
        on_host_returned: Callable[[], None],
        refresh_menu: Callable[[], Sequence[MenuItem]] | None = None,
        *,
        available: bool = True,
    ) -> None:
        self.events = events
        self.refresh_menu = refresh_menu
        self.on_menu_item = on_menu_item
        self.on_host_lost = on_host_lost
        self.on_host_returned = on_host_returned
        self.available = available
        # The look a show() exports: the last one drawn, or ``tray.TrayIcon``'s before its first ``set_state``.
        self.icon_name = ICON_RECORDING
        self.exported_icons: list[str] = []
        self.states: list[str] = []
        self.tooltips: list[str] = []
        self.status_lines: list[str] = []
        self.menus: list[tuple[str, tuple[str, ...]]] = []
        self.menu_ids: list[list[int]] = []
        self.menu_labels: list[list[str]] = []

    def show(self) -> bool:
        """Record the show, and the icon it exports; return whether a tray shows it (set by ``available``)."""
        self.events.append("tray.show")
        self.exported_icons.append(self.icon_name)
        return self.available

    def set_state(self, icon_name: str, tooltip: str, menu: Sequence[MenuItem]) -> None:
        """Record the icon, the tooltip, the menu's labels, and the menu's first line as the status line.

        Parameters
        ----------
        icon_name
            The icon shown.
        tooltip
            The icon's tooltip.
        menu
            The menu's items; the first is the status line, and the items from ``FIRST_WARNING_ITEM_ID`` are warnings.
        """
        self.icon_name = icon_name
        self.states.append(icon_name)
        self.tooltips.append(tooltip)
        self.status_lines.append(menu[0].label)
        warning_labels = tuple(item.label for item in menu if item.item_id >= FIRST_WARNING_ITEM_ID)
        self.menus.append((menu[0].label, warning_labels))
        self.menu_ids.append([item.item_id for item in menu])
        self.menu_labels.append([item.label for item in menu])

    def hide(self) -> None:
        self.events.append("tray.hide")

    def is_shown(self) -> bool:
        """Return whether the tray was shown and not hidden since: the last of the two events decides."""
        shows_and_hides = [event for event in self.events if event in ("tray.show", "tray.hide")]
        return bool(shows_and_hides) and shows_and_hides[-1] == "tray.show"


class FakeSessionControl:
    """Stands in for the session's D-Bus control: it keeps the discard handler it serves, and whether it was closed."""

    def __init__(self, on_discard_request: Callable[[str], str]) -> None:
        self.on_discard_request = on_discard_request
        self.is_closed = False

    def close(self) -> None:
        self.is_closed = True


@dataclass(kw_only=True)
class FakeSessionDependencies(SessionDependencies):
    """``SessionDependencies`` built of the fakes above, typed as the fakes so a test reaches what they recorded.

    Its factories are typed to return the fakes, and its notifier is a ``FakeNotifier``.

    Attributes
    ----------
    clock
        The clock behind ``monotonic`` and ``sleep``.
    recorders, trays, backends, session_controls
        Every recorder, tray icon, OBS backend and served control the factories built, oldest first.
    listening_copy_jobs
        Every listening-copy job launched, oldest first.
    due_marks
        Every due mark written, as (meeting folder, kind, mark), oldest first.
    """

    # These five narrow the base's mutable fields to the fakes, which is unsound in general: only tests assign them,
    # and only with fakes. Pyright flags just the notifier; it does not hold Callable return types invariant.
    make_recorder: Callable[[AudioRecordingPlan, Path], FakeRecorder]
    make_obs_backend: Callable[[Callable[[float], None]], FakeObs]
    notifier: FakeNotifier  # pyright: ignore[reportIncompatibleVariableOverride]
    make_tray: Callable[[Callable[[int], None], Callable[[], None], Callable[[], None]], FakeTray]
    serve_control: Callable[[Callable[[str], str]], FakeSessionControl]
    clock: FakeClock
    recorders: list[FakeRecorder]
    trays: list[FakeTray]
    backends: list[FakeObs]
    session_controls: list[FakeSessionControl]
    listening_copy_jobs: list[ListeningCopyJob]
    due_marks: list[tuple[Path, DueKind, DueMark]]


def make_dependencies(
    events: list[str],
    graph: PipeWireGraph,
    obs_recording_file: Path,
    *,
    obs_failure: str = "",
    tray_available: bool = True,
    missing_tools: list[str] | None = None,
    free_space_gb: int = 500,
    recorder_exit_delay_s: float = 0.0,
    recorder_survives_start: bool = True,
    read_graph: Callable[[], PipeWireGraph] | None = None,
    wireplumber_version: tuple[int, int, int] | None = (0, 5, 13),
    leftover_obs_closes: bool = True,
    transcriber_ready: bool = True,
    notifier_shows_buttons: bool = True,
    invocation_id: str = "",
    shutting_down: bool = False,
) -> FakeSessionDependencies:
    """Return the supervisor's dependencies built of fakes that record what they are asked to do in ``events``.

    Parameters
    ----------
    events
        The list every fake appends what it was asked to do to.
    graph
        The PipeWire graph ``read_graph`` returns, unless ``read_graph`` is given.
    obs_recording_file
        Where the fake OBS writes its video.
    obs_failure
        The error the fake OBS's launch raises; empty for none.
    tray_available
        Whether a tray host shows the fake tray icon.
    missing_tools
        The required tools reported missing.
    free_space_gb
        The free space reported for any folder.
    recorder_exit_delay_s
        How long a fake recorder takes to exit after its interrupt.
    recorder_survives_start
        Whether a fake recorder keeps running after its start, or exits at once like an ffmpeg without its device.
    read_graph
        Replaces the read of ``graph``.
    wireplumber_version
        The WirePlumber version reported, or None for one that cannot be read.
    leftover_obs_closes
        Whether the fake OBS's close of a leftover OBS succeeds.
    transcriber_ready
        Whether the transcriber is reported ready for any language.
    notifier_shows_buttons
        Whether the fake notification server shows buttons.
    invocation_id
        The session unit's invocation ID.
    shutting_down
        Whether the system is reported to be shutting down.

    Returns
    -------
    FakeSessionDependencies
        The dependencies, with the fakes they build and what those recorded.
    """
    clock = FakeClock()
    recorders: list[FakeRecorder] = []
    trays: list[FakeTray] = []
    backends: list[FakeObs] = []
    session_controls: list[FakeSessionControl] = []

    def make_recorder(plan: AudioRecordingPlan, log_file: Path) -> FakeRecorder:
        recorder = FakeRecorder(
            events, plan, log_file, clock, recorder_exit_delay_s, survives_start=recorder_survives_start
        )
        recorders.append(recorder)
        return recorder

    def make_tray(
        on_menu_item: Callable[[int], None], on_host_lost: Callable[[], None], on_host_returned: Callable[[], None]
    ) -> FakeTray:
        tray = FakeTray(events, on_menu_item, on_host_lost, on_host_returned, available=tray_available)
        trays.append(tray)
        return tray

    def make_obs_backend(sleep: Callable[[float], None]) -> FakeObs:
        backend = FakeObs(events, obs_recording_file, sleep, fail_with=obs_failure, leftover_closes=leftover_obs_closes)
        backends.append(backend)
        return backend

    def serve_control(on_discard_request: Callable[[str], str]) -> FakeSessionControl:
        session_control = FakeSessionControl(on_discard_request)
        session_controls.append(session_control)
        return session_control

    listening_copy_jobs: list[ListeningCopyJob] = []

    def launch_listening_copy(job: ListeningCopyJob) -> None:
        recording_kind = job.recording.suffix if job.recording is not None else "none"
        saved_notice_id = job.saved_notice.replaces_id if job.saved_notice is not None else "no-saved"
        events.append(f"listening-copy:{recording_kind}:{saved_notice_id}")
        listening_copy_jobs.append(job)

    due_marks: list[tuple[Path, DueKind, DueMark]] = []

    def mark_work_due(folder: Path, kind: DueKind, mark: DueMark) -> None:
        language_part = "" if mark.language is None else f":{mark.language}"
        events.append(f"due:{kind}{language_part}")
        due_marks.append((folder, kind, mark))

    def is_shutting_down() -> bool:
        events.append("shutting-down?")
        return shutting_down

    return FakeSessionDependencies(
        read_graph=read_graph or (lambda: graph),
        make_recorder=make_recorder,
        make_obs_backend=make_obs_backend,
        notifier=FakeNotifier(events, can_show_buttons=notifier_shows_buttons),
        make_tray=make_tray,
        launch_transcription=lambda recording, language: events.append(f"transcribe:{recording.suffix}:{language}"),
        launch_listening_copy=launch_listening_copy,
        mark_work_due=mark_work_due,
        is_shutting_down=is_shutting_down,
        start_catch_up=lambda: events.append("catch-up"),
        request_stop=lambda: events.append("request_stop"),
        open_folder=lambda folder: events.append(f"open:{folder.name}"),
        probe_audio_stream_count=lambda _recording: 2,
        check_missing_tools=lambda: list(missing_tools or []),
        free_space_gb=lambda _path: free_space_gb,
        now=lambda: FIXED_NOW,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
        read_wireplumber_version=lambda: wireplumber_version,
        is_transcriber_ready=lambda _language: transcriber_ready,
        serve_control=serve_control,
        invocation_id=invocation_id,
        clock=clock,
        recorders=recorders,
        trays=trays,
        backends=backends,
        session_controls=session_controls,
        listening_copy_jobs=listening_copy_jobs,
        due_marks=due_marks,
    )


def make_cli_dependencies(
    paths: RuntimePaths,
    *,
    load_settings: Callable[[], Settings] = lambda: Settings(),
    unit_state: Callable[[str], str] = lambda _unit: INERT_UNIT_STATE,
    start_unit: UnitStarter = lambda *_arguments, **_options: None,
    stop_unit: Callable[..., None] = lambda *_arguments, **_options: None,
    notify: OneOffNotifier = lambda *_arguments, **_options: None,
    wall_clock: Callable[[], float] = lambda: INERT_WALL_CLOCK_S,
    environment: Mapping[str, str] | None = None,
    close_leftover_obs: Callable[[], bool] = lambda: True,
    serve_buttons: Callable[[ButtonNotice, Sequence[NoticeButton]], bool] = lambda _notice, _buttons: True,
    is_interactive: Callable[[], bool] = lambda: False,
    ask: Callable[[str], str] = lambda _prompt: "",
    unit_invocation_id: Callable[[str], str | None] = lambda _unit: None,
    request_discard: Callable[[str], str] = lambda _invocation_id: NOT_THAT_RECORDING_ANSWER,
    notify_replacing: Callable[[Path, str, str], None] = lambda *_arguments, **_options: None,
    tray_introduced_marker_file: Path | None = None,
    read_tray_host_presence: Callable[[], bool | None] = lambda: True,
    read_manager_stop_state: Callable[[], ManagerStopState] = lambda: ManagerStopState.CANNOT_TELL,
    hold_transcription_turn: Callable[[RuntimePaths], contextlib.AbstractContextManager[None]] | None = None,
    sleep: Callable[[float], None] = lambda _seconds: None,
) -> CliDependencies:
    """Return the command line's dependencies with inert stand-ins, but for those a test passes.

    Each keyword stands in for the ``CliDependencies`` field of the same name. An inert stand-in does nothing and
    answers as an idle desktop would: no unit active, nothing typed, a tray that shows icons, no call.
    ``find_launcher`` always returns ``FAKE_LAUNCHER`` and ``is_call_running`` always ``False``; ``monotonic_clock`` is
    always the dataclass's own, and so is ``hold_transcription_turn`` unless a test passes one.

    Parameters
    ----------
    paths
        The runtime folder.
    environment
        The environment the commands see; empty if not given.
    tray_introduced_marker_file
        The first-launch marker; ``TRAY_INTRODUCED_MARKER_NAME`` in ``paths.root`` if not given.
    hold_transcription_turn
        Replaces the real wait for the transcription turn if given.

    Returns
    -------
    CliDependencies
        The dependencies.
    """
    if tray_introduced_marker_file is None:
        tray_introduced_marker_file = paths.root / TRAY_INTRODUCED_MARKER_NAME
    dependencies = CliDependencies(
        paths=paths,
        load_settings=load_settings,
        unit_state=unit_state,
        start_unit=start_unit,
        stop_unit=stop_unit,
        notify=notify,
        wall_clock=wall_clock,
        find_launcher=lambda: FAKE_LAUNCHER,
        environment={} if environment is None else environment,
        close_leftover_obs=close_leftover_obs,
        serve_buttons=serve_buttons,
        is_interactive=is_interactive,
        ask=ask,
        unit_invocation_id=unit_invocation_id,
        request_discard=request_discard,
        notify_replacing=notify_replacing,
        tray_introduced_marker_file=tray_introduced_marker_file,
        read_tray_host_presence=read_tray_host_presence,
        is_call_running=lambda _settings: False,
        read_manager_stop_state=read_manager_stop_state,
        sleep=sleep,
    )
    if hold_transcription_turn is not None:
        dependencies.hold_transcription_turn = hold_transcription_turn
    return dependencies


class FakeScheduler:
    """Stands in for the main loop's timers: ``call_later`` records ``(delay_s, callback)``; a test fires them."""

    def __init__(self) -> None:
        self.pending: list[tuple[float, Callable[[], None]]] = []

    def call_later(self, delay_s: float, callback: Callable[[], None]) -> None:
        """Record a timer to fire ``callback`` after ``delay_s`` seconds; it fires only when a test says so."""
        self.pending.append((delay_s, callback))

    def delays(self) -> list[float]:
        """Return the delays of the timers not fired yet, in the order they were set."""
        return [delay_s for delay_s, _callback in self.pending]

    def fire(self, delay_s: float) -> None:
        """Fire (and remove) the oldest pending timer set for ``delay_s``."""
        for position, (pending_delay_s, callback) in enumerate(self.pending):
            if pending_delay_s == delay_s:
                del self.pending[position]
                callback()
                return
        raise AssertionError(f"no timer pending for {delay_s} s: {self.delays()}")


class FakeUnitStarter:
    """Stands in for ``start_unit``: records each unit it is asked to start, or raises the refusal it was given."""

    def __init__(self, *, refusal: UnitError | None = None) -> None:
        """Start with nothing started.

        Parameters
        ----------
        refusal
            What every start raises, as systemd's refusal; ``None`` starts every unit.
        """
        self.started: list[tuple[str, list[str], dict[str, object]]] = []
        self.refusal = refusal

    def __call__(self, unit: str, command: Sequence[str], **options: object) -> None:
        """Record ``(unit, command, options)`` in ``started``, or raise the refusal.

        Parameters
        ----------
        unit
            The unit's name.
        command
            The command the unit runs.
        **options
            The unit's other settings, such as ``properties`` and ``environment``.

        Raises
        ------
        UnitError
            The refusal, when one was given.
        """
        if self.refusal is not None:
            raise self.refusal
        self.started.append((unit, list(command), options))


class FakeLoadedUnits:
    """Answers whether systemd holds a unit, noting each unit asked about."""

    def __init__(self, loaded_units: set[str]) -> None:
        self.loaded_units = loaded_units
        self.asked: list[str] = []

    def __call__(self, unit: str) -> bool:
        self.asked.append(unit)
        return unit in self.loaded_units


def launched_unit(launch_unit: Callable[..., bool], *job: object, paths: RuntimePaths, now_s: float) -> str:
    """Return the name of the unit ``launch_unit`` starts for ``job`` at the wall-clock time ``now_s``.

    No unit is loaded yet, and the unit is started with ``FAKE_LAUNCHER`` and no environment.

    Parameters
    ----------
    launch_unit
        The launcher of one kind of background unit, such as ``launch_transcription_unit``.
    *job
        Its positional arguments: what the unit works on.
    paths
        The runtime folder its job file goes in.
    now_s
        The wall-clock time it launches at, in seconds.

    Returns
    -------
    str
        The name of the one unit it started.
    """
    start_unit = FakeUnitStarter()
    launch_unit(
        *job,
        paths=paths,
        launcher=FAKE_LAUNCHER,
        environment={},
        start_unit=start_unit,
        is_unit_loaded=FakeLoadedUnits(set()),
        wall_clock=lambda: now_s,
    )
    ((unit, _command, _options),) = start_unit.started
    return unit
