"""``duotape doctor``: a read-only report on everything a recording needs."""

from __future__ import annotations

import os
import shutil
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TextIO

from duotape.audio_devices import (
    DeviceResolutionError,
    apps_capturing_a_microphone,
    bluetooth_headset_of,
    choose_nodes,
    is_personal_output,
    is_speaker_on_the_microphones_headset,
)
from duotape.audio_recorder import PULSE_CLIENT_NAME
from duotape.config import AUDIO_MODE, Settings
from duotape.doctor_report import (
    CheckLevel,
    DoctorCheck,
    feature_shortcoming,
    format_check_line,
    format_summary_line,
    should_use_colour,
)
from duotape.doctor_system import (
    TRANSCRIBER_LABEL,
    TRANSCRIPTION_OFF_NOTE_TEMPLATE,
    SystemReaders,
    check_ffmpeg,
    check_notifications,
    check_obs_recordings_dir,
    check_pygobject,
    check_recordings_dir_privacy,
    check_systemd,
    check_whisper_vad,
)
from duotape.doctor_tray import (
    LauncherEntry,
    check_launcher_entry,
    check_tray_app,
    find_launcher_entry,
    read_tray_unit_state,
)
from duotape.obs_encoder import EncoderChoice, describe_encoder
from duotape.obs_installation import MINIMUM_OBS_VERSION, ObsVersion, format_obs_version, read_obs_version
from duotape.pipewire_graph import AudioNode, PipeWireError, PipeWireGraph, read_graph
from duotape.preflight import MIN_FREE_SPACE_AUDIO_GB, MIN_FREE_SPACE_VIDEO_GB, REQUIRED_TOOLS, free_space_gb
from duotape.session_bus import is_pygobject_available
from duotape.session_bus_checks import (
    notification_server_present,
    read_screencast_portal_version,
    tray_host_present,
)
from duotape.tool_versions import FFMPEG_VERSION_COMMAND, SYSTEMCTL_VERSION_COMMAND
from duotape.wireplumber import (
    AUTOSWITCH_SETTING,
    FAR_SIDE_SAFE_VERSION,
    WirePlumberVersion,
    far_side_risk_message,
    format_version,
    has_settings_command,
    keeps_the_far_side_across_the_switch,
    read_autoswitch_setting,
    read_wireplumber_version,
)

TURN_AUTOSWITCH_ON_COMMAND = f"wpctl settings --save {AUTOSWITCH_SETTING} true"
NOTIFY_SEND = "notify-send"
# How a video line says that video is off: in AUDIO_MODE it is not recorded unless asked for with `start --video`.
VIDEO_OFF_NOTE_TEMPLATE = 'off (mode = "audio"); to record video: {reason}'
# Follows a config problem on the report's first line. A dash, not "; ": the problem may end in a hint's "?".
CONFIG_DEFAULTS_NOTE = "the checks below use the defaults"
NO_SCREEN_SHARE_PORTAL_REASON = (
    "no screen-share portal answers, so OBS cannot capture the screen; "
    "install xdg-desktop-portal and the portal backend for your desktop"
)
SPEAKERS_NOT_HEADPHONES_WARNING = "speakers, not headphones: your track will also hear the other side"
NO_CAPTURING_APP_CHECK = "no other app is capturing a microphone now"
# How the autoswitch warning says the setting stands, after its name.
AUTOSWITCH_OFF_STATE = "is off"
AUTOSWITCH_UNREADABLE_STATE = "could not be read"
TRAY_HOST_PRESENT_CHECK = "tray: a tray host shows icons"
NO_TRAY_HOST_WARNING = "tray: no tray host shows icons; a notification that stays on screen is used"


def _is_video_off(settings: Settings) -> bool:
    """Return whether the settings record audio only, so a video-only shortcoming is not a warning."""
    return settings.default_mode == AUDIO_MODE


def _is_transcription_off(settings: Settings) -> bool:
    """Return whether no transcript follows a recording, so what only transcription needs is not a warning."""
    return not settings.transcribe_after_stop


def _video_shortcoming(label: str, reason: str, *, is_video_off: bool) -> DoctorCheck:
    """Report what video lacks: a warning, or, when video is off, an OK line that keeps the reason.

    Parameters
    ----------
    label
        What the line is about, such as ``"video"``; the line starts with it and a colon.
    reason
        What is missing for video.
    is_video_off
        Whether the settings record audio only.

    Returns
    -------
    DoctorCheck
        An OK line when video is off, else a WARN line.
    """
    off_note_template = VIDEO_OFF_NOTE_TEMPLATE if is_video_off else None
    return feature_shortcoming(label, reason, off_note_template=off_note_template)


def _check_screen_capture(portal_version: int | None, *, is_video_off: bool) -> DoctorCheck:
    """Report whether the desktop offers the screen-share portal that OBS's screen capture needs.

    Parameters
    ----------
    portal_version
        The ScreenCast portal's version, or None when no portal answers.
    is_video_off
        Whether the settings record audio only. Without a portal, the line is then OK and keeps the reason, instead
        of a warning.

    Returns
    -------
    DoctorCheck
        One line about screen capture.
    """
    if portal_version is None:
        return _video_shortcoming("screen capture", NO_SCREEN_SHARE_PORTAL_REASON, is_video_off=is_video_off)
    return DoctorCheck(CheckLevel.OK, f"screen capture: the desktop's screen-share portal (version {portal_version})")


@dataclass(frozen=True)
class WirePlumberReaders:
    """Where ``doctor`` reads WirePlumber's version and its headset autoswitch setting from (replaced in tests)."""

    read_version: Callable[[], WirePlumberVersion | None] = read_wireplumber_version
    read_autoswitch: Callable[[], bool | None] = read_autoswitch_setting


def _check_devices(settings: Settings, graph: PipeWireGraph, wireplumber: WirePlumberReaders) -> list[DoctorCheck]:
    try:
        speaker, microphone = choose_nodes(graph, settings)
    except DeviceResolutionError as err:
        return [DoctorCheck(CheckLevel.FAIL, str(err))]
    checks = [
        DoctorCheck(CheckLevel.OK, f"speaker (the other side): {speaker.description or speaker.name}"),
        DoctorCheck(CheckLevel.OK, f"microphone (you): {microphone.description or microphone.name}"),
    ]
    if not is_personal_output(graph, speaker):
        checks.append(DoctorCheck(CheckLevel.WARN, SPEAKERS_NOT_HEADPHONES_WARNING))
    checks.extend(_check_wireplumber(graph, speaker, microphone, wireplumber))
    return checks


def _check_capturing_apps(settings: Settings, graph: PipeWireGraph) -> DoctorCheck:
    """Name the apps that count as a call now, so one that captures all the time can be ignored.

    Parameters
    ----------
    settings
        The apps the user already ignores.
    graph
        The current audio graph.

    Returns
    -------
    DoctorCheck
        An OK line: a call app capturing is expected, and doctor cannot tell it from an app that always captures.
    """
    # doctor may run while duotape records; its own recorder's stream carries this name.
    ignored_apps = (*settings.ignored_capture_apps, PULSE_CLIENT_NAME)
    capturing_apps = apps_capturing_a_microphone(graph, ignored_apps, own_process_ids=())
    if not capturing_apps:
        return DoctorCheck(CheckLevel.OK, NO_CAPTURING_APP_CHECK)
    app_list = ", ".join(capturing_apps)
    message = (
        f"apps capturing a microphone now, which count as a call: {app_list}; "
        "one that captures all the time belongs in [guard] ignored_capture_apps"
    )
    return DoctorCheck(CheckLevel.OK, message)


def _check_far_side_across_the_switch(version: WirePlumberVersion | None) -> list[DoctorCheck]:
    """Warn when switching the headset to call mode may replace the speaker the far side is recorded from."""
    if version is None:
        safe_version = format_version(FAR_SIDE_SAFE_VERSION)
        message = (
            "WirePlumber's version could not be read ('wireplumber --version'): before "
            f"{safe_version}, a recording started before the call may lose the other side"
        )
        return [DoctorCheck(CheckLevel.WARN, message)]
    if keeps_the_far_side_across_the_switch(version):
        return []
    return [DoctorCheck(CheckLevel.WARN, far_side_risk_message(version))]


def _check_autoswitch(is_autoswitch_on: bool | None) -> list[DoctorCheck]:
    """Warn when WirePlumber may not switch the headset to call mode, which its microphone needs to carry sound."""
    if is_autoswitch_on:
        return []
    state = AUTOSWITCH_OFF_STATE if is_autoswitch_on is False else AUTOSWITCH_UNREADABLE_STATE
    message = (
        f"WirePlumber's {AUTOSWITCH_SETTING} {state}: the headset's microphone is silent unless the headset is in "
        f"call mode; to turn it on, run '{TURN_AUTOSWITCH_ON_COMMAND}'"
    )
    return [DoctorCheck(CheckLevel.WARN, message)]


def _check_wireplumber(
    graph: PipeWireGraph, speaker: AudioNode, microphone: AudioNode, wireplumber: WirePlumberReaders
) -> list[DoctorCheck]:
    """Check what recording a Bluetooth headset's microphone relies on WirePlumber for.

    Parameters
    ----------
    graph
        The current audio graph.
    speaker, microphone
        The devices a recording would use now.
    wireplumber
        Reads WirePlumber's version and its autoswitch setting.

    Returns
    -------
    list[DoctorCheck]
        Warnings when the microphone is a headset's and WirePlumber may not switch the headset to call mode, or may
        lose the far side doing it; otherwise one OK line naming the version.
    """
    version = wireplumber.read_version()
    version_label = "WirePlumber " + (format_version(version) if version is not None else "(version unknown)")
    if bluetooth_headset_of(graph, microphone) is None:
        return [DoctorCheck(CheckLevel.OK, version_label)]
    checks: list[DoctorCheck] = []
    if is_speaker_on_the_microphones_headset(graph, speaker, microphone):
        checks.extend(_check_far_side_across_the_switch(version))
    # WirePlumber 0.4 has no `wpctl settings` to ask; its autoswitch is left unchecked.
    is_autoswitch_on: bool | None = None
    if version is None or has_settings_command(version):
        is_autoswitch_on = wireplumber.read_autoswitch()
        checks.extend(_check_autoswitch(is_autoswitch_on))
    if not checks:
        autoswitch_note = ": puts the headset in call mode while it records" if is_autoswitch_on else ""
        checks.append(DoctorCheck(CheckLevel.OK, f"{version_label}{autoswitch_note}"))
    return checks


def _check_video(
    reason: str | None, read_obs_version: Callable[[], ObsVersion | None], *, is_video_off: bool
) -> DoctorCheck:
    """Report whether video can be recorded, naming OBS's version, or warn when that version cannot be read.

    Parameters
    ----------
    reason
        Why video is unavailable, or None when OBS is ready.
    read_obs_version
        Reads the installed OBS's version.
    is_video_off
        Whether the settings record audio only. A shortcoming is then an OK line that keeps the reason.

    Returns
    -------
    DoctorCheck
        One line about video.
    """
    if reason:
        return _video_shortcoming("video", reason, is_video_off=is_video_off)
    version = read_obs_version()
    if version is None:
        minimum_version = format_obs_version(MINIMUM_OBS_VERSION)
        unreadable = f"OBS's version could not be read ('obs --version'); video needs {minimum_version} or later"
        return _video_shortcoming("video", unreadable, is_video_off=is_video_off)
    return DoctorCheck(CheckLevel.OK, f"video: OBS {format_obs_version(version)} ready")


def _check_transcriber(settings: Settings) -> DoctorCheck:
    """Check that whisper.cpp, the VAD model and every model a transcript may use are present.

    Parameters
    ----------
    settings
        The settings naming the transcriber's files, the default and launcher languages, and the per-language models.

    Returns
    -------
    DoctorCheck
        A warning listing the missing files (an OK line that keeps them, with ``[transcription] enabled = false``), or
        an OK line naming the model the default language uses.
    """
    transcriber = settings.transcriber
    default_language_model = transcriber.model_for(settings.language)
    # A launcher language without a model of its own needs the default model, even if the default language does not.
    launcher_language_models = [transcriber.model_for(language) for language in settings.launcher_languages]
    per_language_models = list(transcriber.models.values())
    needed_files = [
        transcriber.whisper_cli,
        transcriber.vad_model,
        default_language_model,
        *launcher_language_models,
        *per_language_models,
    ]
    # dict.fromkeys drops a file named twice (two languages sharing one model) and keeps the order.
    absent_files = [str(path) for path in dict.fromkeys(needed_files) if not path.exists()]
    if absent_files:
        missing_files = f"missing {', '.join(absent_files)}"
        if _is_transcription_off(settings):
            return feature_shortcoming(
                TRANSCRIBER_LABEL, missing_files, off_note_template=TRANSCRIPTION_OFF_NOTE_TEMPLATE
            )
        return DoctorCheck(CheckLevel.WARN, f"transcriber not ready: {missing_files}")
    has_own_model = settings.language in transcriber.models
    model_source = "from [transcription.models]" if has_own_model else "multilingual default"
    model_description = f"'{settings.language}' uses {default_language_model.name} ({model_source})"
    return DoctorCheck(CheckLevel.OK, f"transcriber: {transcriber.whisper_cli}; {model_description}")


@dataclass(frozen=True)
class DoctorReaders:
    """Where ``collect_checks`` reads the system from; tests pass stand-ins, so nothing real is read.

    Attributes
    ----------
    which
        Finds a command on ``PATH``.
    free_space_gb
        The free space, in whole GB, of the filesystem holding a folder.
    read_graph
        The current audio graph.
    video_reason
        Why video is unavailable, or None when OBS is ready; None asks ``duotape.preflight`` for the settings.
    read_obs_version
        The installed OBS's version.
    read_video_encoder, read_obs_recordings_dir
        The encoder and the recordings folder of OBS's Meeting profile; None reads the profile in OBS's config folder.
    read_screencast_portal_version
        The ScreenCast portal's version, or None when no portal answers.
    has_pygobject
        Whether PyGObject can be imported.
    tray_host_present, notification_server_present
        Whether a tray host shows icons, and whether anything shows notifications.
    read_tray_state, read_launcher_entry
        The tray app's unit state (``active``, ``inactive`` …), and the launcher entry in effect (None when there is
        none).
    wireplumber
        Reads WirePlumber's version and its headset autoswitch setting.
    system
        Reads the tool versions, whisper.cpp's VAD support and libnotify.
    """

    which: Callable[[str], str | None] = shutil.which
    free_space_gb: Callable[..., int] = free_space_gb
    read_graph: Callable[[], PipeWireGraph] = read_graph
    video_reason: Callable[[], str | None] | None = None
    read_obs_version: Callable[[], ObsVersion | None] = read_obs_version
    read_video_encoder: Callable[[], EncoderChoice | None] | None = None
    read_obs_recordings_dir: Callable[[], Path | None] | None = None
    read_screencast_portal_version: Callable[[], int | None] = read_screencast_portal_version
    has_pygobject: Callable[[], bool] = is_pygobject_available
    tray_host_present: Callable[[], bool] = tray_host_present
    notification_server_present: Callable[[], bool] = notification_server_present
    read_tray_state: Callable[[], str] = read_tray_unit_state
    read_launcher_entry: Callable[[], LauncherEntry | None] = find_launcher_entry
    wireplumber: WirePlumberReaders = field(default_factory=WirePlumberReaders)
    system: SystemReaders = field(default_factory=SystemReaders)


# The readers ``duotape doctor`` uses: the real system.
PRODUCTION_READERS = DoctorReaders()


def _tool_checks(readers: DoctorReaders) -> list[DoctorCheck]:
    """Check that the required tools are on ``PATH``, and the versions of systemd and ffmpeg.

    Parameters
    ----------
    readers
        Where ``which`` and the version readers come from.

    Returns
    -------
    list[DoctorCheck]
        The tools line, then a version line for each of systemd and ffmpeg that is installed.
    """
    which = readers.which
    absent_tools = [tool for tool in REQUIRED_TOOLS if which(tool) is None]
    if absent_tools:
        checks = [DoctorCheck(CheckLevel.FAIL, f"missing tools: {', '.join(absent_tools)}")]
    else:
        checks = [DoctorCheck(CheckLevel.OK, "tools: " + ", ".join(REQUIRED_TOOLS))]
    # A missing tool already fails above; it gets no version line.
    if which(SYSTEMCTL_VERSION_COMMAND[0]) is not None:
        checks.append(check_systemd(readers.system.read_systemd_version()))
    if which(FFMPEG_VERSION_COMMAND[0]) is not None:
        checks.append(check_ffmpeg(readers.system.read_ffmpeg_version()))
    return checks


def _check_free_space(available_gb: int, recordings_dir: Path, *, is_video_off: bool) -> DoctorCheck:
    """Fail without room for audio; warn without room for video, unless video is off.

    Parameters
    ----------
    available_gb
        The free space, in whole GB, where recordings are saved.
    recordings_dir
        The recordings folder, which the line names.
    is_video_off
        Whether the settings record audio only. Room for audio but not for video is then an OK line that keeps the
        reason.

    Returns
    -------
    DoctorCheck
        One line about free space.
    """
    space_message = f"{available_gb} GB free for {recordings_dir}"
    if available_gb < MIN_FREE_SPACE_AUDIO_GB:
        return DoctorCheck(CheckLevel.FAIL, space_message)
    if available_gb >= MIN_FREE_SPACE_VIDEO_GB:
        return DoctorCheck(CheckLevel.OK, space_message)
    if is_video_off:
        video_off_note = VIDEO_OFF_NOTE_TEMPLATE.format(reason=f"it needs {MIN_FREE_SPACE_VIDEO_GB} GB")
        return DoctorCheck(CheckLevel.OK, f"{space_message}; video: {video_off_note}")
    return DoctorCheck(CheckLevel.WARN, f"{space_message} (video needs {MIN_FREE_SPACE_VIDEO_GB} GB)")


def _recordings_folder_checks(settings: Settings, readers: DoctorReaders) -> list[DoctorCheck]:
    """Check the free space where recordings are saved, and that the recordings folder is private.

    Parameters
    ----------
    settings
        The recordings folder and the recording mode.
    readers
        Where the free space is read from.

    Returns
    -------
    list[DoctorCheck]
        The free-space line, then any line about the folder's owner and permissions.
    """
    recordings_dir = settings.recordings_dir
    available_gb = readers.free_space_gb(recordings_dir)
    space_check = _check_free_space(available_gb, recordings_dir, is_video_off=_is_video_off(settings))
    return [space_check, *check_recordings_dir_privacy(recordings_dir)]


def _audio_checks(settings: Settings, readers: DoctorReaders) -> list[DoctorCheck]:
    """Check the devices a recording would use, WirePlumber, and the apps that count as a call.

    Parameters
    ----------
    settings
        The chosen devices and the apps the user ignores.
    readers
        Where the audio graph and WirePlumber's state are read from.

    Returns
    -------
    list[DoctorCheck]
        One failure when the audio graph cannot be read; otherwise the device, WirePlumber and capturing-apps lines.
    """
    try:
        graph = readers.read_graph()
    except PipeWireError as err:
        return [DoctorCheck(CheckLevel.FAIL, f"cannot read the audio setup: {err}")]
    return [*_check_devices(settings, graph, readers.wireplumber), _check_capturing_apps(settings, graph)]


def _video_unavailable_reason(settings: Settings, readers: DoctorReaders) -> str | None:
    """Return why video cannot be recorded, asking ``duotape.preflight`` unless a reader is given.

    Parameters
    ----------
    settings
        The settings preflight checks OBS against.
    readers
        Its ``video_reason``, when not None, answers instead of preflight.

    Returns
    -------
    str | None
        Why video is unavailable, or None when OBS is ready.
    """
    if readers.video_reason is not None:
        return readers.video_reason()
    from duotape.preflight import video_unavailable_reason

    return video_unavailable_reason(settings)


def _read_obs_profile(settings: Settings, readers: DoctorReaders) -> tuple[EncoderChoice | None, Path | None]:
    """Return the Meeting profile's encoder and recordings folder, reading OBS's config folder unless given readers.

    Parameters
    ----------
    settings
        The settings naming OBS's profile.
    readers
        The stand-ins for the encoder and the recordings folder, when they are not None.

    Returns
    -------
    tuple[EncoderChoice | None, Path | None]
        The encoder and the recordings folder; each None when the profile does not name one.
    """
    from duotape.obs_setup import default_obs_config_dir, read_profile_encoder, read_profile_recordings_dir

    if readers.read_video_encoder is None:
        video_encoder = read_profile_encoder(default_obs_config_dir(), settings)
    else:
        video_encoder = readers.read_video_encoder()
    if readers.read_obs_recordings_dir is None:
        obs_recordings_dir = read_profile_recordings_dir(default_obs_config_dir(), settings)
    else:
        obs_recordings_dir = readers.read_obs_recordings_dir()
    return video_encoder, obs_recordings_dir


def _video_checks(settings: Settings, readers: DoctorReaders, *, pygobject_available: bool) -> list[DoctorCheck]:
    """Check what recording video needs: OBS, its Meeting profile and, with PyGObject, the screen-share portal.

    Parameters
    ----------
    settings
        The recording mode, the recordings folder and OBS's profile.
    readers
        Where OBS's state and the portal's version are read from.
    pygobject_available
        Whether PyGObject can be imported; without it the screen capture line is left out.

    Returns
    -------
    list[DoctorCheck]
        The video line, the encoder line when the profile names one, a warning when OBS saves elsewhere, and the
        screen capture line.
    """
    is_video_off = _is_video_off(settings)
    reason = _video_unavailable_reason(settings, readers)
    checks = [_check_video(reason, readers.read_obs_version, is_video_off=is_video_off)]
    video_encoder, obs_recordings_dir = _read_obs_profile(settings, readers)
    if video_encoder is not None:
        checks.append(DoctorCheck(CheckLevel.OK, f"video encoder: {describe_encoder(video_encoder)}"))
    checks.extend(check_obs_recordings_dir(obs_recordings_dir, settings.recordings_dir))
    if pygobject_available:
        portal_version = readers.read_screencast_portal_version()
        checks.append(_check_screen_capture(portal_version, is_video_off=is_video_off))
    return checks


def _transcription_checks(settings: Settings, system: SystemReaders) -> list[DoctorCheck]:
    """Check whisper.cpp and its models, and that whisper.cpp can detect voice activity.

    Parameters
    ----------
    settings
        The transcriber's files, the languages and whether transcription is on.
    system
        Where whisper.cpp's VAD support is read from.

    Returns
    -------
    list[DoctorCheck]
        The transcriber line, then a line when whisper.cpp lacks ``--vad``.
    """
    transcriber = settings.transcriber
    transcriber_check = _check_transcriber(settings)
    supports_vad = system.whisper_supports_vad(transcriber)
    is_transcription_off = _is_transcription_off(settings)
    vad_checks = check_whisper_vad(supports_vad, transcriber.whisper_cli, is_transcription_off=is_transcription_off)
    return [transcriber_check, *vad_checks]


def _check_tray_host(has_tray: bool) -> DoctorCheck:
    """Say whether a tray host shows duotape's icon; without one, a notification that stays on screen is used.

    Parameters
    ----------
    has_tray
        Whether a tray host shows icons.

    Returns
    -------
    DoctorCheck
        An OK line with a tray host, else a WARN line.
    """
    if has_tray:
        return DoctorCheck(CheckLevel.OK, TRAY_HOST_PRESENT_CHECK)
    return DoctorCheck(CheckLevel.WARN, NO_TRAY_HOST_WARNING)


def _desktop_checks(readers: DoctorReaders, *, pygobject_available: bool) -> list[DoctorCheck]:
    """Check how the desktop shows a recording, whether the tray app runs, and the launcher entry.

    Parameters
    ----------
    readers
        Where the tray host, the notification server, the tray app's state and the launcher entry are read from.
    pygobject_available
        Whether PyGObject can be imported; without it only the launcher entry is checked.

    Returns
    -------
    list[DoctorCheck]
        The tray, notifications and tray app lines (with PyGObject), then any launcher entry line.
    """
    checks: list[DoctorCheck] = []
    if pygobject_available:
        has_tray = readers.tray_host_present()
        checks.append(_check_tray_host(has_tray))
        notifications_check = check_notifications(
            has_libnotify=readers.system.is_libnotify_available(),
            has_notify_send=readers.which(NOTIFY_SEND) is not None,
            has_notification_server=readers.notification_server_present(),
            has_tray=has_tray,
        )
        checks.append(notifications_check)
        checks.append(check_tray_app(readers.read_tray_state()))
    checks.extend(check_launcher_entry(readers.read_launcher_entry()))
    return checks


def collect_checks(settings: Settings, *, readers: DoctorReaders = PRODUCTION_READERS) -> list[DoctorCheck]:
    """Run every check and return the report lines (nothing is changed).

    Parameters
    ----------
    settings
        duotape's settings.
    readers
        How each check reads the system; tests pass stand-ins. When PyGObject cannot be imported, the report opens
        with that failure and leaves out the screen capture, tray and notifications checks, which need it.

    Returns
    -------
    list[DoctorCheck]
        The report lines, in the order they are printed.
    """
    pygobject_available = readers.has_pygobject()
    # Without PyGObject the screen capture, tray and notifications checks would only repeat this first failure: the
    # video and desktop groups each leave theirs out.
    pygobject_check = check_pygobject(pygobject_available, sys.executable)
    return [
        pygobject_check,
        *_tool_checks(readers),
        *_recordings_folder_checks(settings, readers),
        *_audio_checks(settings, readers),
        *_video_checks(settings, readers, pygobject_available=pygobject_available),
        *_transcription_checks(settings, readers.system),
        *_desktop_checks(readers, pygobject_available=pygobject_available),
    ]


def run_doctor(
    settings: Settings,
    *,
    config_problem: str | None = None,
    collect_checks: Callable[[Settings], list[DoctorCheck]] = collect_checks,
    stream: TextIO | None = None,
    environment: Mapping[str, str] | None = None,
) -> int:
    """Print the report; return 1 when anything failed, else 0.

    Parameters
    ----------
    settings
        duotape's settings; the defaults when the config file could not be loaded.
    config_problem
        Why the config file could not be loaded. The report then starts with a failing line saying so, and the
        checks run on ``settings`` (the defaults).
    collect_checks, stream, environment
        Where the report comes from and goes to, and the environment deciding its colour; tests pass stand-ins.
    """
    checks = collect_checks(settings)
    if config_problem is not None:
        config_failure = f"config: {config_problem} — {CONFIG_DEFAULTS_NOTE}"
        checks = [DoctorCheck(CheckLevel.FAIL, config_failure), *checks]
    output = stream if stream is not None else sys.stdout
    use_colour = should_use_colour(output, os.environ if environment is None else environment)
    for check in checks:
        print(format_check_line(check, use_colour=use_colour), file=output)
    print(format_summary_line(checks), file=output)
    return 1 if any(check.level is CheckLevel.FAIL for check in checks) else 0
