from __future__ import annotations

from dataclasses import replace

from duotape.watchdog import (
    WARNINGS_OF_LOST_MATERIAL,
    DeviceDescriptions,
    HealthInputs,
    HealthWarning,
    WarningLatch,
    assess_health,
    describe_warning,
)

HEALTHY = HealthInputs(
    elapsed_s=600,
    recorder_alive=True,
    speaker_present=True,
    microphone_present=True,
    mic_silent_for_s=0,
    call_in_progress=True,
    sink_has_app_stream=True,
    video_expected=False,
    video_active=None,
)
HEADSET_AND_SPEAKERS = DeviceDescriptions(microphone="USB Headset", speaker="Headphones")
# The other track's meter grew at every check of a 15 s stall, 5 s apart.
GROWTHS_DURING_A_STALL = 3


def test_healthy_session_has_no_warnings() -> None:
    assert assess_health(HEALTHY) == set()


def test_a_stopped_audio_recorder_raises_its_warning() -> None:
    assert assess_health(replace(HEALTHY, recorder_alive=False)) == {HealthWarning.AUDIO_RECORDER_STOPPED}


def test_a_missing_microphone_is_named() -> None:
    assert assess_health(replace(HEALTHY, microphone_present=False)) == {HealthWarning.MICROPHONE_MISSING}
    body = describe_warning(HealthWarning.MICROPHONE_MISSING, HEADSET_AND_SPEAKERS)[1]
    assert body == "USB Headset disappeared; your track may now come from another microphone."


def test_a_missing_speaker_is_named() -> None:
    assert assess_health(replace(HEALTHY, speaker_present=False)) == {HealthWarning.SPEAKER_MISSING}
    body = describe_warning(HealthWarning.SPEAKER_MISSING, HEADSET_AND_SPEAKERS)[1]
    assert body == "Headphones disappeared; the other side's track may now come from another device."


def test_two_missing_devices_are_named_together() -> None:
    both_missing = replace(HEALTHY, microphone_present=False, speaker_present=False)
    assert assess_health(both_missing) == {HealthWarning.DEVICES_MISSING}
    body = describe_warning(HealthWarning.DEVICES_MISSING, HEADSET_AND_SPEAKERS)[1]
    assert body == "USB Headset and Headphones disappeared; both tracks may now come from other devices."


def test_a_headset_that_is_both_devices_is_named_once() -> None:
    headset = DeviceDescriptions("Bluetooth Headphones", "Bluetooth Headphones")
    _summary, body = describe_warning(HealthWarning.DEVICES_MISSING, headset)
    assert body == "Bluetooth Headphones disappeared; both tracks may now come from other devices."


def test_all_missing_device_warnings_share_a_summary() -> None:
    missing = (HealthWarning.MICROPHONE_MISSING, HealthWarning.SPEAKER_MISSING, HealthWarning.DEVICES_MISSING)
    assert {describe_warning(warning, HEADSET_AND_SPEAKERS)[0] for warning in missing} == {
        "Recording device disconnected"
    }


def test_a_dead_microphone_may_be_muted() -> None:
    body = describe_warning(HealthWarning.MIC_SILENT, HEADSET_AND_SPEAKERS)[1]
    assert "The track from USB Headset has carried no sound at all for 10 seconds." in body
    assert "It may be muted, or a Bluetooth headset" in body


def test_the_mic_counts_as_silent_from_ten_seconds() -> None:
    assert assess_health(replace(HEALTHY, mic_silent_for_s=9)) == set()
    assert assess_health(replace(HEALTHY, mic_silent_for_s=10)) == {HealthWarning.MIC_SILENT}


def test_mic_silent_description_states_how_long() -> None:
    _summary, body = describe_warning(HealthWarning.MIC_SILENT, HEADSET_AND_SPEAKERS)
    assert "10 seconds" in body


def test_routing_only_after_two_minutes_and_during_a_call() -> None:
    unrouted = replace(HEALTHY, sink_has_app_stream=False)
    assert assess_health(replace(unrouted, elapsed_s=119)) == set()
    assert assess_health(replace(unrouted, elapsed_s=120)) == {HealthWarning.CALL_NOT_ROUTED}
    assert assess_health(replace(unrouted, call_in_progress=False)) == set()


def test_video_stopped_only_when_expected() -> None:
    assert assess_health(replace(HEALTHY, video_expected=True, video_active=False)) == {HealthWarning.VIDEO_STOPPED}
    assert assess_health(replace(HEALTHY, video_expected=True, video_active=True)) == set()
    assert assess_health(replace(HEALTHY, video_expected=False, video_active=False)) == set()


def test_the_latch_reports_a_warning_once_when_it_starts_and_once_when_it_clears() -> None:
    latch = WarningLatch()
    assert latch.update({HealthWarning.MIC_SILENT}) == ({HealthWarning.MIC_SILENT}, set())
    assert latch.update({HealthWarning.MIC_SILENT}) == (set(), set())
    assert latch.update(set()) == (set(), {HealthWarning.MIC_SILENT})


def test_every_warning_has_a_description() -> None:
    for warning in HealthWarning:
        summary, body = describe_warning(warning, HEADSET_AND_SPEAKERS)
        assert summary and body


def test_a_stalled_microphone_track_warns_only_while_the_recorder_runs() -> None:
    far_side_advancing = replace(HEALTHY, far_side_growths_since_mic_grew=GROWTHS_DURING_A_STALL)
    assert assess_health(replace(far_side_advancing, mic_stalled_for_s=14)) == set()
    assert assess_health(replace(far_side_advancing, mic_stalled_for_s=15)) == {HealthWarning.MIC_TRACK_STALLED}
    # A dead recorder writes no levels either, and already has a warning of its own.
    dead_recorder = replace(HEALTHY, recorder_alive=False, mic_stalled_for_s=60)
    assert assess_health(dead_recorder) == {HealthWarning.AUDIO_RECORDER_STOPPED}


def test_a_stalled_far_side_track_warns_only_while_the_recorder_runs() -> None:
    mic_advancing = replace(HEALTHY, mic_growths_since_far_side_grew=GROWTHS_DURING_A_STALL)
    assert assess_health(replace(mic_advancing, far_side_stalled_for_s=14.9)) == set()
    assert assess_health(replace(mic_advancing, far_side_stalled_for_s=15)) == {HealthWarning.FAR_SIDE_TRACK_STALLED}
    # A dead recorder writes no levels either, and already has a warning of its own.
    dead_recorder = replace(HEALTHY, recorder_alive=False, far_side_stalled_for_s=60)
    assert assess_health(dead_recorder) == {HealthWarning.AUDIO_RECORDER_STOPPED}


def test_the_far_side_warning_names_the_recorded_speaker() -> None:
    _summary, body = describe_warning(HealthWarning.FAR_SIDE_TRACK_STALLED, HEADSET_AND_SPEAKERS)
    assert "Headphones" in body


def test_a_stalled_track_is_not_named_while_the_other_track_is_frozen_too() -> None:
    # ffmpeg reads both inputs in step, so a device that stops delivering audio freezes the other meter too, within
    # a second. At one check the other meter may not have reached the threshold yet: that names nobody.
    far_side_frozen_too = replace(HEALTHY, mic_stalled_for_s=15, far_side_stalled_for_s=10)
    assert assess_health(replace(far_side_frozen_too, far_side_growths_since_mic_grew=1)) == set()
    # It can grow once at each edge of one stall: its last line after a check, and its first after the stall.
    held_up_at_both_edges = replace(HEALTHY, mic_stalled_for_s=15, far_side_growths_since_mic_grew=2)
    assert assess_health(held_up_at_both_edges) == set()
    mic_frozen_too = replace(HEALTHY, mic_stalled_for_s=10, far_side_stalled_for_s=15)
    assert assess_health(replace(mic_frozen_too, mic_growths_since_far_side_grew=1)) == set()


def test_a_track_that_has_only_just_resumed_does_not_blame_the_other() -> None:
    # After a stall that held up both tracks, the meters resume up to a second apart, the stopped device's first. A
    # check in between sees that meter grown once and the other still frozen: the frozen one was only held up.
    far_side_back_first = replace(HEALTHY, mic_stalled_for_s=20, far_side_growths_since_mic_grew=1)
    assert assess_health(far_side_back_first) == set()
    mic_back_first = replace(HEALTHY, far_side_stalled_for_s=20, mic_growths_since_far_side_grew=1)
    assert assess_health(mic_back_first) == set()


def test_a_named_track_stays_named_while_the_other_pauses() -> None:
    # A stream that ends lets the other track go on, which may then pause (a Bluetooth hiccup) without the ended one
    # coming back; withdrawing the warning would leave it out of the last notification.
    other_paused = replace(HEALTHY, mic_stalled_for_s=30, far_side_stalled_for_s=5)
    assert assess_health(replace(other_paused, far_side_growths_since_mic_grew=4)) == {HealthWarning.MIC_TRACK_STALLED}


def test_two_stalled_tracks_raise_one_warning_that_blames_neither_device() -> None:
    both_stalled = replace(HEALTHY, mic_stalled_for_s=20, far_side_stalled_for_s=15)
    assert assess_health(both_stalled) == {HealthWarning.BOTH_TRACKS_STALLED}
    # A dead recorder writes no levels either, and already has a warning of its own.
    dead_recorder = replace(HEALTHY, recorder_alive=False, mic_stalled_for_s=60, far_side_stalled_for_s=60)
    assert assess_health(dead_recorder) == {HealthWarning.AUDIO_RECORDER_STOPPED}


def test_a_stalled_microphone_track_is_named() -> None:
    _summary, body = describe_warning(HealthWarning.MIC_TRACK_STALLED, HEADSET_AND_SPEAKERS)
    assert body == (
        "No audio has arrived from USB Headset for 15 seconds, so you are not being recorded. "
        "Stop and start again if the call goes on."
    )


def test_the_warning_for_two_stalled_tracks_names_both_devices() -> None:
    _summary, body = describe_warning(HealthWarning.BOTH_TRACKS_STALLED, HEADSET_AND_SPEAKERS)
    assert "USB Headset" in body and "Headphones" in body


def test_only_warnings_of_a_stopped_recorder_or_track_count_as_lost_material() -> None:
    assert {
        HealthWarning.AUDIO_RECORDER_STOPPED,
        HealthWarning.MIC_TRACK_STALLED,
        HealthWarning.FAR_SIDE_TRACK_STALLED,
        HealthWarning.BOTH_TRACKS_STALLED,
        HealthWarning.VIDEO_STOPPED,
    } == WARNINGS_OF_LOST_MATERIAL
