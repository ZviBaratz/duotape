"""``serve_buttons``: a notification re-shown with buttons and served in a GLib main loop, against fake libraries."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from duotape.button_notice import (
    BUTTON_WAIT_LIMIT_S,
    OPEN_FOLDER_ACTION,
    OPEN_HANDOFF_GRACE_S,
    OPEN_TRANSCRIPT_ACTION,
    PLAY_ACTION,
    ButtonNotice,
    ButtonWait,
    NoticeButton,
    saved_buttons,
    serve_buttons,
    transcript_buttons,
)
from duotape.notifications import ACTIONS_CAPABILITY, Urgency

FOLDER = Path("/meetings/2026-12-01-standup")
LISTENING_COPY = FOLDER / "listening.m4a"
TRANSCRIPT = FOLDER / "transcript.md"
SAVED_BODY = "Standup, in 2026-12-01-standup"
REPLACED_ID = 4242
ACTIVATION_TOKEN = "token-1"
SAVED = ButtonNotice("Saved 00:42", SAVED_BODY, "duotape", Urgency.NORMAL, replaces_id=REPLACED_ID)
SAVED_BUTTONS = saved_buttons(FOLDER, LISTENING_COPY)


class FakeNotification:
    """Records what ``serve_buttons`` builds; ``made`` lists every instance."""

    made: list[FakeNotification] = []
    token_to_report: str | None = ACTIVATION_TOKEN

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.actions: list[tuple[str, str]] = []
        self.action_callbacks: dict[str, Callable[..., None]] = {}
        self.handlers: dict[str, Callable[..., None]] = {}
        self.urgency: int | None = None
        self.timeout: int | None = None
        self.show_count = 0
        FakeNotification.made.append(self)

    def set_urgency(self, urgency: int) -> None:
        self.urgency = urgency

    def set_timeout(self, timeout: int) -> None:
        self.timeout = timeout

    def add_action(self, action_id: str, label: str, callback: Callable[..., None], user_data: object) -> None:
        self.actions.append((action_id, label))
        self.action_callbacks[action_id] = callback

    def connect(self, signal_name: str, handler: Callable[..., None]) -> None:
        self.handlers[signal_name] = handler

    def get_activation_token(self) -> str | None:
        return FakeNotification.token_to_report

    def show(self) -> None:
        self.show_count += 1

    def click(self, action_id: str) -> None:
        self.action_callbacks[action_id](self, action_id, None)

    def close(self) -> None:
        self.handlers["closed"](self)


class NotificationWithoutTokens(FakeNotification):
    get_activation_token = None  # type: ignore[assignment]


class FakeNotify:
    EXPIRES_NEVER = 0
    EXPIRES_DEFAULT = -1
    Notification = FakeNotification

    def __init__(self, caps: list[str], init_succeeds: bool = True) -> None:
        self.caps = caps
        self.init_succeeds = init_succeeds
        self.init_app_names: list[str] = []

    @staticmethod
    def Urgency(value: int) -> int:  # noqa: N802  (mirrors the libnotify enum constructor)
        return value

    def init(self, app_name: str) -> bool:
        self.init_app_names.append(app_name)
        return self.init_succeeds

    def get_server_caps(self) -> list[str]:
        return self.caps


class FakeGLibError(Exception):
    """Stands in for GLib.Error."""


class UnshowableNotification(FakeNotification):
    def show(self) -> None:
        raise FakeGLibError("no server")


class FakeGLib:
    """A GLib whose main loop plays a script: each step is called, in order, until the loop is quit."""

    def __init__(self, script: list[Callable[[FakeGLib], None]]) -> None:
        self.script = script
        self.timeouts: list[tuple[int, Callable[[], bool]]] = []
        self.removed_sources: list[int] = []
        self.run_count = 0
        self.is_quit = False
        glib = self

        class MainLoop:
            def run(self) -> None:
                glib.run_count += 1
                for step in glib.script:
                    if glib.is_quit:
                        return
                    step(glib)

            def quit(self) -> None:
                glib.is_quit = True

        self.MainLoop = MainLoop

    def timeout_add_seconds(self, seconds: int, callback: Callable[[], bool]) -> int:
        self.timeouts.append((seconds, callback))
        return len(self.timeouts)

    def source_remove(self, source_id: int) -> bool:
        self.removed_sources.append(source_id)
        return True

    def fire_timeout(self, index: int = -1) -> None:
        self.timeouts[index][1]()


class OpenerCalls:
    """Fake openers: record each call and keep ``on_done`` for the test to run when the open is finished."""

    def __init__(self, finishes_at_once: bool = False) -> None:
        self.finishes_at_once = finishes_at_once
        self.file_opens: list[tuple[Path, str | None]] = []
        self.folder_opens: list[tuple[Path, str]] = []
        self.pending_done: list[Callable[[], None]] = []

    def open_file(self, file: Path, *, activation_token: str | None = "", on_done: Callable[[], None]) -> None:
        self.file_opens.append((file, activation_token))
        self._finish_or_keep(on_done)

    def open_folder(self, folder: Path, *, activation_token: str = "", on_done: Callable[[], None]) -> None:
        self.folder_opens.append((folder, activation_token))
        self._finish_or_keep(on_done)

    def _finish_or_keep(self, on_done: Callable[[], None]) -> None:
        if self.finishes_at_once:
            on_done()
        else:
            self.pending_done.append(on_done)


def click(action_id: str) -> Callable[[FakeGLib], None]:
    return lambda _glib: FakeNotification.made[-1].click(action_id)


def close_notification(_glib: FakeGLib) -> None:
    FakeNotification.made[-1].close()


def finish_open(_glib: FakeGLib) -> None:
    openers.pending_done.pop(0)()


def pass_the_handoff_grace(glib: FakeGLib) -> None:
    """Fire the grace timeout that the done open started (the time limit's source is the first)."""
    glib.fire_timeout(index=1)


def record_quit_state_in(observed: list[bool]) -> Callable[[FakeGLib], None]:
    return lambda glib: observed.append(glib.is_quit)


openers = OpenerCalls()


@pytest.fixture(autouse=True)
def fresh_fakes() -> None:
    global openers
    FakeNotification.made = []
    FakeNotification.token_to_report = ACTIVATION_TOKEN
    openers = OpenerCalls()


def serve(
    notice: ButtonNotice = SAVED,
    buttons: list[NoticeButton] = SAVED_BUTTONS,
    *,
    script: list[Callable[[FakeGLib], None]] | None = None,
    caps: list[str] | None = None,
    notify: FakeNotify | None = None,
    glib: FakeGLib | None = None,
    wait_limit_s: int = BUTTON_WAIT_LIMIT_S,
    glib_available: bool = True,
    libnotify_available: bool = True,
) -> tuple[bool, FakeGLib]:
    notify = notify or FakeNotify(caps if caps is not None else [ACTIONS_CAPABILITY, "body"])
    glib = glib or FakeGLib(script or [])
    served = serve_buttons(
        notice,
        buttons,
        wait_limit_s=wait_limit_s,
        load_libnotify=lambda: (notify, FakeGLibError) if libnotify_available else None,
        load_gio=lambda: (object(), glib) if glib_available else None,
        open_folder=openers.open_folder,
        open_file=openers.open_file,
    )
    return served, glib


def test_the_buttons_are_play_then_open_folder_and_open_transcript_then_open_folder() -> None:
    assert saved_buttons(FOLDER, LISTENING_COPY) == [
        NoticeButton(PLAY_ACTION, "Play", LISTENING_COPY, opens_folder=False),
        NoticeButton(OPEN_FOLDER_ACTION, "Open folder", FOLDER, opens_folder=True),
    ]
    assert [button.action_id for button in saved_buttons(FOLDER, None)] == [OPEN_FOLDER_ACTION]
    assert transcript_buttons(TRANSCRIPT) == [
        NoticeButton(OPEN_TRANSCRIPT_ACTION, "Open transcript", TRANSCRIPT, opens_folder=False),
        NoticeButton(OPEN_FOLDER_ACTION, "Open folder", FOLDER, opens_folder=True),
    ]


def test_without_the_actions_capability_nothing_is_shown() -> None:
    served, glib = serve(caps=["body"])
    assert served is False
    assert FakeNotification.made == [] and glib.run_count == 0


def test_without_libnotify_nothing_is_shown() -> None:
    served, glib = serve(libnotify_available=False)
    assert served is False and FakeNotification.made == [] and glib.run_count == 0


def test_without_glib_nothing_is_shown() -> None:
    served, _glib = serve(glib_available=False)
    assert served is False and FakeNotification.made == []


def test_a_failed_init_shows_nothing() -> None:
    served, glib = serve(notify=FakeNotify([ACTIONS_CAPABILITY], init_succeeds=False))
    assert served is False and FakeNotification.made == [] and glib.run_count == 0


def test_a_show_that_raises_returns_false_without_waiting() -> None:
    notify = FakeNotify([ACTIONS_CAPABILITY])
    notify.Notification = UnshowableNotification  # type: ignore[assignment]
    served, glib = serve(notify=notify)
    assert served is False and glib.run_count == 0 and glib.timeouts == []


def test_the_notice_replaces_its_id_with_its_text_and_buttons() -> None:
    served, _glib = serve(script=[close_notification])
    assert served is True
    (made,) = FakeNotification.made
    assert made.kwargs == {"id": REPLACED_ID, "summary": "Saved 00:42", "body": SAVED_BODY, "icon_name": "duotape"}
    assert made.actions == [("play", "Play"), ("open-folder", "Open folder")] and made.show_count == 1
    assert "closed" in made.handlers


def test_the_body_is_escaped_once() -> None:
    raw_body = "Q&A <draft> in a&b"
    notice = ButtonNotice("Saved 00:42", raw_body, "duotape", Urgency.NORMAL)
    serve(notice, script=[close_notification])
    assert FakeNotification.made[0].kwargs["body"] == "Q&amp;A &lt;draft&gt; in a&amp;b"


def test_a_click_opens_its_target_and_ends_the_wait_once_the_open_is_done() -> None:
    served, glib = serve(script=[click(PLAY_ACTION), finish_open, pass_the_handoff_grace])
    assert served is True
    assert openers.file_opens == [(LISTENING_COPY, ACTIVATION_TOKEN)]
    assert openers.folder_opens == []
    assert glib.is_quit


def test_a_folder_button_opens_the_folder_with_the_token() -> None:
    serve(script=[click(OPEN_FOLDER_ACTION), finish_open])
    assert openers.folder_opens == [(FOLDER, ACTIVATION_TOKEN)]
    assert openers.file_opens == []


def test_a_missing_activation_token_is_passed_as_an_empty_string() -> None:
    FakeNotification.token_to_report = None
    serve(script=[click(OPEN_FOLDER_ACTION), finish_open])
    assert openers.folder_opens == [(FOLDER, "")]


def test_a_notification_without_activation_tokens_opens_with_an_empty_token() -> None:
    notify = FakeNotify([ACTIONS_CAPABILITY])
    notify.Notification = NotificationWithoutTokens  # type: ignore[assignment]
    serve(notify=notify, script=[click(PLAY_ACTION), finish_open])
    assert openers.file_opens == [(LISTENING_COPY, "")]


def test_the_wait_does_not_end_while_an_open_is_pending() -> None:
    observed: list[bool] = []

    def record_quit_state(glib: FakeGLib) -> None:
        observed.append(glib.is_quit)

    serve(script=[click(PLAY_ACTION), record_quit_state, finish_open])
    assert observed == [False]


def test_a_close_during_an_open_waits_for_the_open() -> None:
    quit_after_close: list[bool] = []

    def record_quit_state(glib: FakeGLib) -> None:
        quit_after_close.append(glib.is_quit)

    script = [click(PLAY_ACTION), close_notification, record_quit_state, finish_open, pass_the_handoff_grace]
    served, glib = serve(script=script)
    assert served is True
    assert quit_after_close == [False]
    assert glib.is_quit


def test_a_click_whose_open_finishes_at_once_ends_the_wait() -> None:
    openers.finishes_at_once = True
    served, glib = serve(script=[click(PLAY_ACTION), pass_the_handoff_grace])
    assert served is True and glib.is_quit


def test_the_wait_lingers_after_an_open_is_handed_off() -> None:
    observed: list[bool] = []
    record_quit_state = record_quit_state_in(observed)
    script = [
        click(PLAY_ACTION),
        finish_open,
        record_quit_state,
        close_notification,
        record_quit_state,
        lambda glib: glib.fire_timeout(index=0),
        record_quit_state,
        pass_the_handoff_grace,
    ]
    served, glib = serve(script=script)
    assert served is True
    # Not quit after the open, a close or the time limit during the grace; quit once the grace has passed.
    assert observed == [False, False, False]
    assert glib.is_quit
    assert [seconds for seconds, _callback in glib.timeouts] == [BUTTON_WAIT_LIMIT_S, OPEN_HANDOFF_GRACE_S]
    assert OPEN_HANDOFF_GRACE_S == 5


def test_a_second_click_is_ignored() -> None:
    serve(script=[click(PLAY_ACTION), click(OPEN_FOLDER_ACTION), finish_open])
    assert openers.file_opens == [(LISTENING_COPY, ACTIVATION_TOKEN)]
    assert openers.folder_opens == []


def test_a_closed_notice_ends_the_wait() -> None:
    served, glib = serve(script=[close_notification])
    assert served is True and glib.is_quit
    assert openers.file_opens == [] and openers.folder_opens == []


def test_the_wait_ends_after_ten_minutes() -> None:
    served, glib = serve(script=[lambda glib: glib.fire_timeout()])
    assert served is True and glib.is_quit
    assert [seconds for seconds, _callback in glib.timeouts] == [600]
    # The source fired, so it is already gone and must not be removed again.
    assert glib.removed_sources == []


def test_the_wait_limit_is_the_registered_timeout() -> None:
    _served, glib = serve(script=[close_notification], wait_limit_s=90)
    assert [seconds for seconds, _callback in glib.timeouts] == [90]


def test_the_timeout_callback_does_not_repeat() -> None:
    _served, glib = serve(script=[lambda glib: None, lambda glib: glib.fire_timeout()])
    assert glib.timeouts[-1][1]() is False


def test_an_early_end_removes_the_timeout_source() -> None:
    _served, glib = serve(script=[close_notification])
    assert glib.removed_sources == [1]


def test_a_click_whose_open_fails_still_ends_the_wait() -> None:
    # The openers log a failure and still call on_done (file_manager.run_fallback_then_done).
    openers.finishes_at_once = True
    served, glib = serve(script=[click(OPEN_FOLDER_ACTION), pass_the_handoff_grace])
    assert served is True and glib.is_quit


class WaitEvents:
    """Counts what a ``ButtonWait`` does."""

    def __init__(self) -> None:
        self.finish_count = 0
        self.grace_count = 0
        self.wait = ButtonWait(self._finish, self._finish_after_grace)

    def _finish(self) -> None:
        self.finish_count += 1

    def _finish_after_grace(self) -> None:
        self.grace_count += 1


def test_a_click_after_a_close_is_ignored() -> None:
    events = WaitEvents()
    events.wait.notification_closed()
    assert events.wait.accept_click() is False
    assert events.finish_count == 1


def test_an_open_done_after_the_time_limit_changes_nothing() -> None:
    events = WaitEvents()
    assert events.wait.accept_click() is True
    events.wait.time_limit_passed()
    events.wait.open_is_done()
    assert (events.finish_count, events.grace_count) == (1, 0)


def test_the_time_limit_ends_the_wait_while_an_open_is_pending() -> None:
    events = WaitEvents()
    events.wait.accept_click()
    events.wait.notification_closed()
    assert events.finish_count == 0
    events.wait.time_limit_passed()
    assert events.finish_count == 1
    assert events.wait.has_timed_out is True


def test_a_critical_notice_never_expires() -> None:
    notice = ButtonNotice("Warning", "Mic is silent", "duotape-warning", Urgency.CRITICAL)
    serve(notice, script=[close_notification])
    made = FakeNotification.made[0]
    assert made.urgency == int(Urgency.CRITICAL) and made.timeout == FakeNotify.EXPIRES_NEVER


def test_a_normal_notice_expires_by_default() -> None:
    serve(script=[close_notification])
    made = FakeNotification.made[0]
    assert made.urgency == int(Urgency.NORMAL) and made.timeout == FakeNotify.EXPIRES_DEFAULT
