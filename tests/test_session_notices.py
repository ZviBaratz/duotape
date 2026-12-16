"""What the session's notice builders say, where a session cannot show it.

The supervisor's tests in test_session.py pin the texts as shown; this holds what no audio setup reaches.
"""

from __future__ import annotations

from duotape.audio_devices import ResolvedDevices
from duotape.pipewire_graph import AudioNode
from duotape.session_notices import describe_recording_notice

SHARED_SPEAKERS = ResolvedDevices(
    speaker=AudioNode(id=1, name="speaker_node", description="Room Speaker", media_class="Audio/Sink", device_id=None),
    microphone=AudioNode(
        id=2, name="microphone_node", description="Room Microphone", media_class="Audio/Source", device_id=None
    ),
    speaker_is_personal=False,
    recording_switches_the_speakers_headset=True,
)


def test_the_shared_speakers_line_comes_before_the_far_side_risk() -> None:
    # A far-side risk needs the speaker to be the headset that switches, which is personal, so no session shows both
    # lines; the order still holds for the day one can.
    notice = describe_recording_notice(
        "audio",
        SHARED_SPEAKERS,
        far_side_warning="The other side may not be recorded",
        is_folder_private=True,
        video_note="",
        is_tray_shown=True,
    )
    assert notice.body.splitlines() == [
        "Mic: Room Microphone",
        "Speaker: Room Speaker",
        "Speakers in use: your track will also pick up the other side.",
        "The other side may not be recorded.",
    ]
