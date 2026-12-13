from __future__ import annotations

import stat
import subprocess
import types
from pathlib import Path

import pytest

from duotape import notifications
from duotape.notifications import (
    MAX_NOTIFICATION_ID,
    Notifier,
    Urgency,
    notify_once,
    notify_replacing,
    send_with_notify_send,
)
from duotape.package_data import (
    ICON_APP,
    ICON_RECORDING,
    ICON_RECORDING_WARNING,
    ICON_WARNING,
    PACKAGE_DATA_DIR,
)
from system_requirements import needs_gi

DESKTOP_TEMPLATE_SUFFIX = ".desktop.in"


def installed_launcher_ids() -> set[str]:
    """Return the desktop file IDs install-desktop installs (``duotape.desktop.in`` becomes ``duotape.desktop``)."""
    templates = PACKAGE_DATA_DIR.glob(f"*{DESKTOP_TEMPLATE_SUFFIX}")
    launcher_ids = {template.name.removesuffix(DESKTOP_TEMPLATE_SUFFIX) for template in templates}
    assert launcher_ids, "no desktop templates found"
    return launcher_ids


class FakeNotification:
    def __init__(self, summary: str, body: str, icon: str) -> None:
        self.timeouts: list[int] = []
        self.closed = False

    @classmethod
    def new(cls, summary: str, body: str, icon: str) -> FakeNotification:
        return cls(summary, body, icon)

    def update(self, summary: str, body: str, icon: str) -> None:
        pass

    def clear_actions(self) -> None:
        pass

    def set_urgency(self, urgency: int) -> None:
        pass

    def set_timeout(self, timeout: int) -> None:
        self.timeouts.append(timeout)

    def add_action(self, *arguments: object) -> None:
        pass

    def show(self) -> None:
        pass

    def close(self) -> None:
        self.closed = True


class FakeNotify:
    EXPIRES_NEVER = 0
    EXPIRES_DEFAULT = -1
    Notification = FakeNotification

    @staticmethod
    def Urgency(value: int) -> int:  # noqa: N802  (mirrors the libnotify enum constructor)
        return value

    @staticmethod
    def init(_app_name: str) -> bool:
        return True


def test_a_notification_that_stops_being_critical_expires_again() -> None:
    notifier = Notifier(notify_module=FakeNotify, glib_error=RuntimeError)
    notifier.show("recording", "Recording", "…", urgency=Urgency.CRITICAL)
    notifier.show("recording", "Saved 01:00", "…", urgency=Urgency.NORMAL)
    notification = notifier._notifications_by_key["recording"]
    assert notification.timeouts == [FakeNotify.EXPIRES_NEVER, FakeNotify.EXPIRES_DEFAULT]


def test_the_id_of_a_shown_notification_is_known() -> None:
    class IdAssigningNotification(FakeNotification):
        def show(self) -> None:
            self.props = types.SimpleNamespace(id=7)

    class IdAssigningNotify(FakeNotify):
        Notification = IdAssigningNotification

    notifier = Notifier(notify_module=IdAssigningNotify, glib_error=RuntimeError)
    notifier.show("recording", "Saved 01:00", "…")
    assert notifier.notification_id("recording") == 7
    assert notifier.notification_id("never-shown") == 0


def test_a_notification_sent_through_notify_send_has_no_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifications, "load_libnotify", lambda: None)
    monkeypatch.setattr(notifications, "send_with_notify_send", lambda *arguments: None)
    notifier = Notifier()
    notifier.show("recording", "Saved 01:00", "…")
    assert notifier.notification_id("recording") == 0


def notifier_with_server_caps(caps: object) -> Notifier:
    class CapsNotify(FakeNotify):
        @staticmethod
        def get_server_caps() -> object:
            if isinstance(caps, Exception):
                raise caps
            return caps

    return Notifier(notify_module=CapsNotify, glib_error=RuntimeError)


def test_buttons_need_the_actions_capability() -> None:
    assert notifier_with_server_caps([]).can_show_buttons() is False
    assert notifier_with_server_caps(["body", "actions"]).can_show_buttons() is True


def test_a_failed_capability_query_means_no_buttons() -> None:
    assert notifier_with_server_caps(RuntimeError("no server")).can_show_buttons() is False


def test_a_server_that_reports_no_capabilities_means_no_buttons() -> None:
    assert notifier_with_server_caps(None).can_show_buttons() is False


def test_without_libnotify_there_are_no_buttons(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(notifications, "load_libnotify", lambda: None)
    assert Notifier().can_show_buttons() is False


def test_a_libnotify_that_fails_to_initialize_falls_back_to_notify_send(monkeypatch: pytest.MonkeyPatch) -> None:
    class UninitializableNotification(FakeNotification):
        def show(self) -> None:
            raise AssertionError("libnotify was used although it did not initialize")

    class UninitializableNotify(FakeNotify):
        Notification = UninitializableNotification

        @staticmethod
        def init(_app_name: str) -> bool:
            return False

        @staticmethod
        def get_server_caps() -> list[str]:
            return ["actions"]

    sent_commands = record_notify_send(monkeypatch)
    notifier = Notifier(notify_module=UninitializableNotify, glib_error=RuntimeError)
    notifier.show("recording", "Saved 01:00", "…")
    assert [command[0] for command in sent_commands] == ["notify-send"]
    assert notifier.can_show_buttons() is False
    assert notifier.notification_id("recording") == 0


def test_close_closes_and_forgets() -> None:
    notifier = Notifier(notify_module=FakeNotify, glib_error=RuntimeError)
    notifier.show("warning:mic-silent", "Mic", "…", urgency=Urgency.CRITICAL)
    notification = notifier._notifications_by_key["warning:mic-silent"]
    notifier.close("warning:mic-silent")
    assert notification.closed and "warning:mic-silent" not in notifier._notifications_by_key


# GNOME ties a notification whose app name matches an installed launcher ("duotape" -> duotape.desktop) to that app,
# and deletes all of the app's notifications as soon as the process that sent them exits (seen 2026-11-24): "Saved",
# "Transcript ready" and the crash alert vanished before anyone could read them.


def test_supervisor_notifications_are_not_tied_to_the_launcher() -> None:
    init_app_names: list[str] = []

    class NotifyRecordingInit(FakeNotify):
        @staticmethod
        def init(app_name: str) -> bool:
            init_app_names.append(app_name)
            return True

    Notifier(notify_module=NotifyRecordingInit, glib_error=RuntimeError)
    assert len(init_app_names) == 1
    assert init_app_names[0] not in installed_launcher_ids()


def test_one_off_notifications_are_not_tied_to_the_launcher(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_commands: list[list[str]] = []

    def record_command(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        sent_commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(notifications.subprocess, "run", record_command)
    notify_once("Transcript ready", "/recordings/meeting_transcript.md", load_libnotify=lambda: None)
    app_name_options = [argument for argument in sent_commands[0] if argument.startswith("--app-name=")]
    assert len(app_name_options) == 1
    assert app_name_options[0].removeprefix("--app-name=") not in installed_launcher_ids()


@needs_gi
def test_without_the_notify_typelib_notifications_go_through_notify_send(monkeypatch: pytest.MonkeyPatch) -> None:
    # The libnotify typelib (gir1.2-notify-0.7 on Debian and Ubuntu) is the likeliest thing missing on a fresh
    # machine. Its absence used to crash the supervisor at the start, before anything was recorded or reported.
    import gi

    def typelib_is_missing(namespace: str, _version: str) -> None:
        raise ValueError(f"Namespace {namespace} not available")

    sent_commands: list[list[str]] = []

    def record_command(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        sent_commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(gi, "require_version", typelib_is_missing)
    monkeypatch.setattr(notifications.subprocess, "run", record_command)
    notifier = Notifier()
    notifier.show("recording", "Recording · audio only", "Mic: built-in", urgency=Urgency.CRITICAL)
    notifier.close("recording")
    assert len(sent_commands) == 1
    assert sent_commands[0][0] == "notify-send"
    assert "Recording · audio only" in sent_commands[0]
    assert "--urgency=critical" in sent_commands[0]


class RecordingNotification(FakeNotification):
    shown: list[tuple[str, str]] = []

    def __init__(self, summary: str, body: str, icon: str) -> None:
        super().__init__(summary, body, icon)
        self.summary, self.body = summary, body

    def show(self) -> None:
        RecordingNotification.shown.append((self.summary, self.body))


class RecordingNotify(FakeNotify):
    Notification = RecordingNotification
    init_app_names: list[str] = []

    @staticmethod
    def init(app_name: str) -> bool:
        RecordingNotify.init_app_names.append(app_name)
        return True


RECORDING_LIBNOTIFY = (RecordingNotify, RuntimeError)


class UnshowableNotification(FakeNotification):
    def show(self) -> None:
        raise RuntimeError("org.freedesktop.Notifications was not provided by any .service files")


class UnshowableNotify(FakeNotify):
    Notification = UnshowableNotification


def record_notify_send(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    sent_commands: list[list[str]] = []

    def record_command(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        sent_commands.append(command)
        return subprocess.CompletedProcess(command, 0)

    monkeypatch.setattr(notifications.subprocess, "run", record_command)
    return sent_commands


def notify_send_is_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_notify_send(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        raise FileNotFoundError(command[0])

    monkeypatch.setattr(notifications.subprocess, "run", no_notify_send)


def test_a_one_off_notification_goes_through_notify_send_first(monkeypatch: pytest.MonkeyPatch) -> None:
    # notify-send is cut off after a few seconds; libnotify would wait 25 s for a server that hangs.
    sent_commands = record_notify_send(monkeypatch)
    RecordingNotification.shown.clear()
    notify_once("Transcript ready", "/recordings/m_transcript.md", load_libnotify=lambda: RECORDING_LIBNOTIFY)
    assert sent_commands[0][0] == "notify-send"
    assert RecordingNotification.shown == []


def test_without_notify_send_a_one_off_notification_uses_libnotify(monkeypatch: pytest.MonkeyPatch) -> None:
    # The crash alert used notify-send only; without it, a crash was a single journal line.
    notify_send_is_missing(monkeypatch)
    RecordingNotification.shown.clear()
    RecordingNotify.init_app_names.clear()
    notify_once(
        "Recording stopped unexpectedly",
        "It is in /recordings/m",
        load_libnotify=lambda: RECORDING_LIBNOTIFY,
    )
    assert RecordingNotification.shown == [("Recording stopped unexpectedly", "It is in /recordings/m")]
    assert RecordingNotify.init_app_names[0] not in installed_launcher_ids()


@pytest.mark.parametrize("libnotify", [None, (UnshowableNotify, RuntimeError)], ids=["no typelib", "cannot show"])
def test_with_no_way_to_notify_a_one_off_notification_goes_to_stderr(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], libnotify
) -> None:
    notify_send_is_missing(monkeypatch)
    notify_once("Recording stopped unexpectedly", "It is in /recordings/m", load_libnotify=lambda: libnotify)
    assert "Recording stopped unexpectedly" in capsys.readouterr().err


def test_a_notify_send_that_fails_is_not_retried_through_libnotify(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # notify-send runs but no server answers; libnotify would ask the same server, and could wait 25 s for it.
    def no_server(command: list[str], **_options: object) -> subprocess.CompletedProcess[bytes]:
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(notifications.subprocess, "run", no_server)
    RecordingNotification.shown.clear()
    notify_once("Recording stopped unexpectedly", "It is in /recordings/m", load_libnotify=lambda: RECORDING_LIBNOTIFY)
    assert RecordingNotification.shown == []
    assert "Recording stopped unexpectedly" in capsys.readouterr().err


def test_notify_send_shows_the_icon_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_commands = record_notify_send(monkeypatch)
    notify_once("Transcription failed", "no model", Urgency.CRITICAL, icon=ICON_WARNING, load_libnotify=lambda: None)
    send_with_notify_send("Transcription failed", "no model", Urgency.CRITICAL, ICON_WARNING)
    assert [f"--icon={ICON_WARNING}" in command for command in sent_commands] == [True, True]


def test_without_notify_send_libnotify_shows_the_icon_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    notify_send_is_missing(monkeypatch)
    icons_shown: list[str] = []

    class IconRecordingNotification(RecordingNotification):
        def __init__(self, summary: str, body: str, icon: str) -> None:
            super().__init__(summary, body, icon)
            icons_shown.append(icon)

    class IconRecordingNotify(RecordingNotify):
        Notification = IconRecordingNotification

    notify_once(
        "Recording stopped unexpectedly",
        "It is in /recordings/m",
        icon=ICON_WARNING,
        load_libnotify=lambda: (IconRecordingNotify, Exception),
    )
    assert icons_shown == [ICON_WARNING]


def notify_send_fallback_icon(monkeypatch: pytest.MonkeyPatch, icon: str) -> str:
    """Show one notification through the Notifier's ``notify-send`` fallback; return the icon it was sent with."""
    sent_commands = record_notify_send(monkeypatch)
    monkeypatch.setattr(notifications, "load_libnotify", lambda: None)
    Notifier().show("recording", "Saving…", "Finishing the recording files.", icon=icon)
    icon_option = next(argument for argument in sent_commands[0] if argument.startswith("--icon="))
    return icon_option.removeprefix("--icon=")


def test_the_notifiers_notify_send_fallback_keeps_a_non_red_icon(monkeypatch: pytest.MonkeyPatch) -> None:
    assert notify_send_fallback_icon(monkeypatch, ICON_WARNING) == ICON_WARNING


@pytest.mark.parametrize(
    ("red_icon", "icon_sent_instead"),
    [(ICON_RECORDING, ICON_APP), (ICON_RECORDING_WARNING, ICON_WARNING)],
)
def test_the_notifiers_notify_send_fallback_never_sends_a_red_icon(
    monkeypatch: pytest.MonkeyPatch, red_icon: str, icon_sent_instead: str
) -> None:
    # notify-send can neither replace nor close a notification, so a red one would outlive the stop.
    assert notify_send_fallback_icon(monkeypatch, red_icon) == icon_sent_instead


def test_the_notifiers_libnotify_path_keeps_the_red_icons() -> None:
    icons_shown: list[str] = []

    class IconRecordingNotification(FakeNotification):
        def __init__(self, summary: str, body: str, icon: str) -> None:
            super().__init__(summary, body, icon)
            icons_shown.append(icon)

        def update(self, summary: str, body: str, icon: str) -> None:
            icons_shown.append(icon)

    class IconRecordingNotify(FakeNotify):
        Notification = IconRecordingNotification

    notifier = Notifier(notify_module=IconRecordingNotify, glib_error=RuntimeError)
    notifier.show("recording", "Recording", "…", icon=ICON_RECORDING)
    notifier.show("warning:mic-silent", "Mic", "…", icon=ICON_RECORDING_WARNING)
    assert icons_shown == [ICON_RECORDING, ICON_RECORDING_WARNING]


MARKUP_BODY = "Fish & Chips <b>Headset</b> disappeared"
ESCAPED_MARKUP_BODY = "Fish &amp; Chips &lt;b&gt;Headset&lt;/b&gt; disappeared"


def bodies_shown_through_libnotify(notify_module: type[FakeNotify], shows: int = 1) -> list[str]:
    """Show ``MARKUP_BODY`` through a libnotify fake and return the bodies it was handed.

    Parameters
    ----------
    notify_module
        The fake libnotify module; its ``Notification`` is replaced by one that records each body.
    shows
        How many times to show a notification, each under its own key.

    Returns
    -------
    list[str]
        The body of every notification the fake received, in order.
    """
    bodies: list[str] = []

    class BodyRecordingNotification(FakeNotification):
        def __init__(self, summary: str, body: str, icon: str) -> None:
            super().__init__(summary, body, icon)
            bodies.append(body)

    notify_module.Notification = BodyRecordingNotification
    notifier = Notifier(notify_module=notify_module, glib_error=RuntimeError)
    for index in range(shows):
        notifier.show(f"key{index}", "Summary <&>", MARKUP_BODY)
    return bodies


def test_a_body_starting_with_a_dash_is_not_taken_for_an_option(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_commands = record_notify_send(monkeypatch)
    notify_once("--hint=x", "--action=x")
    command = sent_commands[0]
    assert command[-3:] == ["--", "--hint=x", "--action=x"]


def test_notify_send_gets_the_body_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_commands = record_notify_send(monkeypatch)
    send_with_notify_send("Summary <&>", MARKUP_BODY)
    assert sent_commands[0][-2:] == ["Summary <&>", ESCAPED_MARKUP_BODY]


def test_libnotify_gets_the_body_escaped_by_a_server_that_renders_markup() -> None:
    assert bodies_shown_through_libnotify(type("MarkupNotify", (FakeNotify,), {})) == [ESCAPED_MARKUP_BODY]


def test_libnotify_escapes_the_body_even_for_a_server_without_body_markup() -> None:
    # The capability is never asked: a failed query reads as "no markup", and a daemon can be swapped mid-session.
    class PlainTextNotify(FakeNotify):
        @staticmethod
        def get_server_caps() -> list[str]:
            return ["actions", "body"]

    assert bodies_shown_through_libnotify(PlainTextNotify) == [ESCAPED_MARKUP_BODY]


def test_a_body_is_escaped_once_however_often_it_is_shown() -> None:
    bodies = bodies_shown_through_libnotify(type("TwiceNotify", (FakeNotify,), {}), shows=2)
    assert bodies == [ESCAPED_MARKUP_BODY, ESCAPED_MARKUP_BODY]


def test_an_updated_notification_gets_the_body_escaped_once() -> None:
    updated_bodies: list[str] = []

    class UpdatedNotification(FakeNotification):
        def update(self, summary: str, body: str, icon: str) -> None:
            updated_bodies.append(body)

    class UpdatingNotify(FakeNotify):
        Notification = UpdatedNotification

    notifier = Notifier(notify_module=UpdatingNotify, glib_error=RuntimeError)
    notifier.show("key", "Summary", "a & b")
    notifier.show("key", "Summary", "a & b")
    assert updated_bodies == ["a &amp; b"]


def test_a_one_off_notification_is_escaped_once_through_notify_send(monkeypatch: pytest.MonkeyPatch) -> None:
    sent_commands = record_notify_send(monkeypatch)
    notify_once("Saved", "a & b", load_libnotify=lambda: RECORDING_LIBNOTIFY)
    assert sent_commands[0][-1] == "a &amp; b"


def test_a_one_off_libnotify_notification_gets_the_body_escaped(monkeypatch: pytest.MonkeyPatch) -> None:
    notify_send_is_missing(monkeypatch)
    RecordingNotification.shown.clear()
    notify_once("Saved", MARKUP_BODY, load_libnotify=lambda: RECORDING_LIBNOTIFY)
    assert RecordingNotification.shown == [("Saved", ESCAPED_MARKUP_BODY)]


class IdKeepingNotification(FakeNotification):
    """A notification that, like the server's, gets an id when first shown and keeps one it was given."""

    created: list[IdKeepingNotification] = []
    next_server_id = 41

    def __init__(self, summary: str, body: str, icon: str) -> None:
        super().__init__(summary, body, icon)
        self.props = types.SimpleNamespace(id=0)
        self.given_id: int | None = None
        self.summary, self.body = summary, body
        IdKeepingNotification.created.append(self)

    def set_property(self, name: str, value: int) -> None:
        assert name == "id"
        self.given_id = value
        self.props.id = value

    def show(self) -> None:
        if not self.props.id:
            IdKeepingNotification.next_server_id += 1
            self.props.id = IdKeepingNotification.next_server_id


class IdKeepingNotify(FakeNotify):
    Notification = IdKeepingNotification


ID_KEEPING_LIBNOTIFY = (IdKeepingNotify, RuntimeError)


def test_launch_notices_replace_each_other(tmp_path: Path) -> None:
    id_file = tmp_path / "launch-notice-id"
    IdKeepingNotification.created.clear()
    notify_replacing(id_file, "duotape is in the tray", "…", load_libnotify=lambda: ID_KEEPING_LIBNOTIFY)
    first, *_ = IdKeepingNotification.created
    assert first.given_id is None
    assert id_file.read_text() == str(first.props.id)
    assert stat.S_IMODE(id_file.stat().st_mode) == 0o600
    notify_replacing(id_file, "duotape is in the tray", "…", load_libnotify=lambda: ID_KEEPING_LIBNOTIFY)
    assert IdKeepingNotification.created[1].given_id == first.props.id
    assert id_file.read_text() == str(first.props.id)


@pytest.mark.parametrize("stored", [None, "", "  \n", "not a number", "-3", "0", "2147483648"], ids=repr)
def test_an_absent_empty_or_unparsable_id_means_no_id(tmp_path: Path, stored: str | None) -> None:
    id_file = tmp_path / "launch-notice-id"
    if stored is not None:
        id_file.write_text(stored)
    IdKeepingNotification.created.clear()
    notify_replacing(id_file, "duotape is in the tray", "…", load_libnotify=lambda: ID_KEEPING_LIBNOTIFY)
    assert IdKeepingNotification.created[0].given_id is None


def test_without_libnotify_a_launch_notice_goes_through_notify_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    sent_commands = record_notify_send(monkeypatch)
    id_file = tmp_path / "launch-notice-id"
    notify_replacing(id_file, "duotape is in the tray", "…", load_libnotify=lambda: None)
    assert sent_commands[0][0] == "notify-send"
    assert not id_file.exists()


def test_a_launch_notice_that_cannot_be_shown_or_remembered_raises_nothing(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    notify_replacing(
        tmp_path / "launch-notice-id",
        "duotape is in the tray",
        "…",
        load_libnotify=lambda: (UnshowableNotify, RuntimeError),
    )
    assert "duotape is in the tray" in capsys.readouterr().err
    notify_replacing(
        tmp_path / "missing-folder" / "launch-notice-id",
        "duotape is in the tray",
        "…",
        load_libnotify=lambda: ID_KEEPING_LIBNOTIFY,
    )


def test_a_largest_possible_id_is_kept(tmp_path: Path) -> None:
    id_file = tmp_path / "launch-notice-id"
    id_file.write_text(str(MAX_NOTIFICATION_ID))
    IdKeepingNotification.created.clear()
    notify_replacing(id_file, "duotape is in the tray", "…", load_libnotify=lambda: ID_KEEPING_LIBNOTIFY)
    assert IdKeepingNotification.created[0].given_id == MAX_NOTIFICATION_ID


def test_a_libnotify_that_cannot_start_falls_back_to_notify_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class UninitializableNotify(IdKeepingNotify):
        @staticmethod
        def init(_app_name: str) -> bool:
            return False

    sent_commands = record_notify_send(monkeypatch)
    IdKeepingNotification.created.clear()
    id_file = tmp_path / "launch-notice-id"
    notify_replacing(
        id_file, "duotape is in the tray", "…", load_libnotify=lambda: (UninitializableNotify, RuntimeError)
    )
    assert sent_commands[0][0] == "notify-send"
    assert IdKeepingNotification.created == []
    assert not id_file.exists()
