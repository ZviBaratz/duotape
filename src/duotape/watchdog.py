"""Health checks for a running session, and the wording of the warnings they raise."""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

# Digital zeros for this long mean the microphone or its Bluetooth link is gone (a live mic is never all zeros).
MIC_SILENT_AFTER_S = 10
# The recorder writes a level every second; this long without one means the track has stopped delivering audio.
# ffmpeg 7 and later read both inputs in step, so a device that stops delivering holds up the other track too: both
# meters freeze within a second, and resume up to a second apart (seen 2026-11-30). A stall is therefore put on one
# device only once the other track's meter has grown at this many checks since the stalled one last grew. A stall
# that held up both gives the held-up meter one growth at each edge at most (its last line just after a check, its
# first just before the stopped device's); a track that ended sees three by its 15th second, one check every 5 s.
TRACK_STALLED_AFTER_S = 15
OTHER_TRACK_GROWTHS_TO_NAME_A_STALL = 3
ROUTING_CHECK_AFTER_S = 120
MISSING_DEVICE_SUMMARY = "Recording device disconnected"
# The other warnings' fixed words; a body that names a device is built where the devices are known.
AUDIO_RECORDER_STOPPED_SUMMARY = "Audio recorder stopped"
AUDIO_RECORDER_STOPPED_BODY = (
    "The separate-track audio is no longer being recorded. Stop and start again if the call goes on."
)
MIC_SILENT_SUMMARY = "Your microphone seems dead"
MIC_TRACK_STALLED_SUMMARY = "Your microphone track has stopped"
FAR_SIDE_TRACK_STALLED_SUMMARY = "The other side's track has stopped"
BOTH_TRACKS_STALLED_SUMMARY = "No audio is arriving"
CALL_NOT_ROUTED_SUMMARY = "Is the call using this speaker?"
VIDEO_STOPPED_SUMMARY = "Video recording stopped"
VIDEO_STOPPED_BODY = "OBS is no longer recording; the audio recording continues."


class HealthWarning(StrEnum):
    """Something wrong with a running recording."""

    AUDIO_RECORDER_STOPPED = "audio-recorder-stopped"
    MICROPHONE_MISSING = "microphone-missing"
    SPEAKER_MISSING = "speaker-missing"
    DEVICES_MISSING = "devices-missing"
    MIC_SILENT = "mic-silent"
    MIC_TRACK_STALLED = "mic-track-stalled"
    FAR_SIDE_TRACK_STALLED = "far-side-track-stalled"
    BOTH_TRACKS_STALLED = "both-tracks-stalled"
    CALL_NOT_ROUTED = "call-not-routed"
    VIDEO_STOPPED = "video-stopped"


# The warnings that mean recorded material is missing, whatever the user intended: a recorder or one of its tracks
# stopped. When one is still active as the recording ends, the last notification repeats it. The others can be
# deliberate (a microphone muted for a call one only listens to, a headset put away just before stopping), so they
# end with the session.
WARNINGS_OF_LOST_MATERIAL = frozenset(
    {
        HealthWarning.AUDIO_RECORDER_STOPPED,
        HealthWarning.MIC_TRACK_STALLED,
        HealthWarning.FAR_SIDE_TRACK_STALLED,
        HealthWarning.BOTH_TRACKS_STALLED,
        HealthWarning.VIDEO_STOPPED,
    }
)


@dataclass(frozen=True)
class HealthInputs:
    """One observation of the session.

    Attributes
    ----------
    elapsed_s
        Seconds since the session started.
    recorder_alive
        Whether the audio recorder is running.
    speaker_present, microphone_present
        Whether the recorded nodes still exist.
    mic_silent_for_s
        How long the microphone track has been at digital silence.
    call_in_progress
        Whether another application is capturing from a microphone (a call is running).
    sink_has_app_stream
        Whether any application plays into the recorded speaker.
    video_expected
        Whether this session records video.
    video_active
        Whether OBS reports it is recording (None when unknown).
    mic_stalled_for_s
        How long no audio at all has arrived on the microphone track (its level meter stopped advancing).
    far_side_stalled_for_s
        The same for the far side's track. Silence on the far side still advances its meter. Both read 0 when the
        meter grew since the previous check.
    far_side_growths_since_mic_grew, mic_growths_since_far_side_grew
        At how many checks the other track's meter grew since this one's last grew (``TwoTrackStallTracker``).
    """

    elapsed_s: float
    recorder_alive: bool
    speaker_present: bool
    microphone_present: bool
    mic_silent_for_s: float
    call_in_progress: bool
    sink_has_app_stream: bool
    video_expected: bool
    video_active: bool | None
    mic_stalled_for_s: float = 0.0
    far_side_stalled_for_s: float = 0.0
    far_side_growths_since_mic_grew: int = 0
    mic_growths_since_far_side_grew: int = 0


def assess_health(inputs: HealthInputs) -> set[HealthWarning]:
    """Return the warnings that apply to this observation."""
    warnings: set[HealthWarning] = set()
    if not inputs.recorder_alive:
        warnings.add(HealthWarning.AUDIO_RECORDER_STOPPED)
    warnings |= _missing_device_warning(inputs)
    if inputs.mic_silent_for_s >= MIC_SILENT_AFTER_S:
        warnings.add(HealthWarning.MIC_SILENT)
    # A dead recorder writes no levels either, and has its own warning.
    if inputs.recorder_alive:
        warnings |= _track_stall_warnings(inputs)
    call_misrouted = inputs.call_in_progress and not inputs.sink_has_app_stream
    if inputs.elapsed_s >= ROUTING_CHECK_AFTER_S and call_misrouted:
        warnings.add(HealthWarning.CALL_NOT_ROUTED)
    if inputs.video_expected and inputs.video_active is False:
        warnings.add(HealthWarning.VIDEO_STOPPED)
    return warnings


def _missing_device_warning(inputs: HealthInputs) -> set[HealthWarning]:
    """Return the one warning that names which recorded devices have disappeared (none when both are there)."""
    if not inputs.microphone_present and not inputs.speaker_present:
        return {HealthWarning.DEVICES_MISSING}
    if not inputs.microphone_present:
        return {HealthWarning.MICROPHONE_MISSING}
    if not inputs.speaker_present:
        return {HealthWarning.SPEAKER_MISSING}
    return set()


def _track_stall_warnings(inputs: HealthInputs) -> set[HealthWarning]:
    """Return the warning for tracks whose meters stopped, naming a device only when the other track went on."""
    is_mic_stalled = inputs.mic_stalled_for_s >= TRACK_STALLED_AFTER_S
    is_far_side_stalled = inputs.far_side_stalled_for_s >= TRACK_STALLED_AFTER_S
    if is_mic_stalled and is_far_side_stalled:
        return {HealthWarning.BOTH_TRACKS_STALLED}
    if is_mic_stalled and inputs.far_side_growths_since_mic_grew >= OTHER_TRACK_GROWTHS_TO_NAME_A_STALL:
        return {HealthWarning.MIC_TRACK_STALLED}
    if is_far_side_stalled and inputs.mic_growths_since_far_side_grew >= OTHER_TRACK_GROWTHS_TO_NAME_A_STALL:
        return {HealthWarning.FAR_SIDE_TRACK_STALLED}
    # Nothing has stopped for 15 s, or one meter has and the other has grown at two checks at most since. Either the
    # other froze too, more recently (one stall holding up both: a later check raises the warning for both), or it
    # has just resumed after such a stall (the stopped meter follows within a second; the next check is clear).
    # Once named, a track stays named while the other pauses, since that count does not fall.
    return set()


@dataclass(frozen=True)
class DeviceDescriptions:
    """How the recorded devices are named to the user.

    Attributes
    ----------
    microphone, speaker
        The PipeWire description of the device, or its node name when it has none.
    """

    microphone: str
    speaker: str


def describe_warning(warning: HealthWarning, devices: DeviceDescriptions) -> tuple[str, str]:
    """Return the notification summary and body for a warning, naming the devices it concerns.

    Parameters
    ----------
    warning
        The health warning.
    devices
        How the recorded microphone and speaker are named (their descriptions, or node names without one).

    Returns
    -------
    tuple[str, str]
        The summary, which is plain text with no device names, and the body, which names the devices it concerns.
    """
    microphone = devices.microphone
    speaker = devices.speaker
    # A headset is both devices: it is named once, not twice.
    disappeared_devices = microphone if microphone == speaker else f"{microphone} and {speaker}"
    descriptions = {
        HealthWarning.AUDIO_RECORDER_STOPPED: (
            AUDIO_RECORDER_STOPPED_SUMMARY,
            AUDIO_RECORDER_STOPPED_BODY,
        ),
        HealthWarning.MICROPHONE_MISSING: (
            MISSING_DEVICE_SUMMARY,
            f"{microphone} disappeared; your track may now come from another microphone.",
        ),
        HealthWarning.SPEAKER_MISSING: (
            MISSING_DEVICE_SUMMARY,
            f"{speaker} disappeared; the other side's track may now come from another device.",
        ),
        HealthWarning.DEVICES_MISSING: (
            MISSING_DEVICE_SUMMARY,
            f"{disappeared_devices} disappeared; both tracks may now come from other devices.",
        ),
        HealthWarning.MIC_SILENT: (
            MIC_SILENT_SUMMARY,
            f"The track from {microphone} has carried no sound at all for {MIC_SILENT_AFTER_S} seconds. "
            "It may be muted, or a Bluetooth headset may have dropped its link.",
        ),
        HealthWarning.MIC_TRACK_STALLED: (
            MIC_TRACK_STALLED_SUMMARY,
            f"No audio has arrived from {microphone} for {TRACK_STALLED_AFTER_S} seconds, so you are not being "
            "recorded. Stop and start again if the call goes on.",
        ),
        HealthWarning.FAR_SIDE_TRACK_STALLED: (
            FAR_SIDE_TRACK_STALLED_SUMMARY,
            f"No audio has arrived from {speaker} for {TRACK_STALLED_AFTER_S} seconds, so the other "
            "side is not being recorded. Stop and start again if the call goes on.",
        ),
        HealthWarning.BOTH_TRACKS_STALLED: (
            BOTH_TRACKS_STALLED_SUMMARY,
            f"Neither {microphone} nor {speaker} has delivered audio for {TRACK_STALLED_AFTER_S} "
            "seconds. One of them has stopped, which holds up both tracks. Stop and start again if the call goes on.",
        ),
        HealthWarning.CALL_NOT_ROUTED: (
            CALL_NOT_ROUTED_SUMMARY,
            f"Nothing is playing into {speaker}, so the other side is not being recorded. "
            "Set the call's speaker to it.",
        ),
        HealthWarning.VIDEO_STOPPED: (
            VIDEO_STOPPED_SUMMARY,
            VIDEO_STOPPED_BODY,
        ),
    }
    return descriptions[warning]


class WarningLatch:
    """Remembers which warnings are active, so each is notified once when it starts and once when it clears."""

    def __init__(self) -> None:
        self._active: set[HealthWarning] = set()

    @property
    def active(self) -> set[HealthWarning]:
        """The warnings currently active."""
        return set(self._active)

    def update(self, current: set[HealthWarning]) -> tuple[set[HealthWarning], set[HealthWarning]]:
        """Record the current warnings; return the ones that are new and the ones that cleared."""
        new_warnings = current - self._active
        cleared_warnings = self._active - current
        self._active = set(current)
        return new_warnings, cleared_warnings
