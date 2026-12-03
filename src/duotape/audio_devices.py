"""Choosing what a session records: one speaker (whose monitor is the far side) and one microphone.

duotape records the devices the system or the config names, and never changes a profile or a default device. A
Bluetooth headset whose microphone is recorded is switched to call mode by WirePlumber itself, for as long as
something records from it, and back afterwards.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass

from duotape.config import Settings
from duotape.pipewire_graph import AudioDevice, AudioNode, PipeWireGraph, foreign_streams

DEFAULT_DEVICE = "default"
SPEAKER_ROLE = "speaker"
MICROPHONE_ROLE = "microphone"
# Form factors of devices worn on the head; PipeWire's Bluetooth support names a speaker "speaker", "portable",
# "hifi" or "car". "hands-free" and "handsfree" are both in its list.
PERSONAL_FORM_FACTORS = ("headset", "headphone", "hands-free", "handsfree")
PERSONAL_NAME_HINTS = ("headphone", "headset")
# PipeWire's names for a Bluetooth headset's call profiles (HFP/HSP): "headset-head-unit", and its codec variants
# such as "headset-head-unit-msbc".
CALL_PROFILE_PREFIX = "headset-head-unit"


class DeviceResolutionError(RuntimeError):
    """Raised when there is no usable speaker or microphone to record."""


@dataclass(frozen=True)
class ResolvedDevices:
    """The devices one session records.

    Attributes
    ----------
    speaker
        The sink whose monitor carries the far side.
    microphone
        The source that carries the user's voice.
    speaker_is_personal
        Whether the speaker is headphones or a headset; if not, the microphone also picks up the far side.
    recording_switches_the_speakers_headset
        Whether recording the microphone will make WirePlumber switch the Bluetooth headset that is also the
        speaker to call mode; WirePlumber before 0.5.13 then replaces the speaker node.
    """

    speaker: AudioNode
    microphone: AudioNode
    speaker_is_personal: bool
    recording_switches_the_speakers_headset: bool


def _has_role(node: AudioNode, role: str) -> bool:
    """Return whether a node can serve as the speaker or the microphone, whichever ``role`` names."""
    return node.is_speaker if role == SPEAKER_ROLE else node.is_microphone


def _choose_node(graph: PipeWireGraph, configured_name: str, default_name: str | None, role: str) -> AudioNode:
    node_name = default_name if configured_name == DEFAULT_DEVICE else configured_name
    if not node_name:
        raise DeviceResolutionError(f"no default {role}: connect or select one in the sound settings")
    node = graph.node_by_name(node_name)
    if node is None or not _has_role(node, role):
        raise DeviceResolutionError(f"the {role} '{node_name}' is not available")
    return node


def choose_nodes(graph: PipeWireGraph, settings: Settings) -> tuple[AudioNode, AudioNode]:
    """Pick the speaker and microphone from the settings, falling back to the current defaults.

    Parameters
    ----------
    graph
        The current graph.
    settings
        ``speaker`` and ``microphone`` are node names or ``"default"``.

    Returns
    -------
    tuple[AudioNode, AudioNode]
        The speaker and the microphone.

    Raises
    ------
    DeviceResolutionError
        If a default is missing or a configured node does not exist.
    """
    speaker = _choose_node(graph, settings.speaker, graph.default_sink_name, SPEAKER_ROLE)
    microphone = _choose_node(graph, settings.microphone, graph.default_source_name, MICROPHONE_ROLE)
    return speaker, microphone


def is_personal_output(graph: PipeWireGraph, node: AudioNode) -> bool:
    """Return whether a speaker node is headphones or a headset (so the microphone does not hear the far side)."""
    device = graph.device_by_id(node.device_id) if node.device_id is not None else None
    if device is not None and device.form_factor in PERSONAL_FORM_FACTORS:
        return True
    searchable_text = f"{node.name} {node.description}".casefold()
    return any(hint in searchable_text for hint in PERSONAL_NAME_HINTS)


def bluetooth_headset_of(graph: PipeWireGraph, node: AudioNode) -> AudioDevice | None:
    """Return the Bluetooth device a speaker or microphone node belongs to, or None (a virtual or wired node)."""
    device = graph.device_by_id(node.device_id) if node.device_id is not None else None
    return device if device is not None and device.is_bluetooth else None


def is_speaker_on_the_microphones_headset(graph: PipeWireGraph, speaker: AudioNode, microphone: AudioNode) -> bool:
    """Return whether the microphone is a Bluetooth headset's and the speaker is the same headset's."""
    headset = bluetooth_headset_of(graph, microphone)
    return headset is not None and speaker.device_id == headset.id


def _recording_switches_the_speakers_headset(graph: PipeWireGraph, speaker: AudioNode, microphone: AudioNode) -> bool:
    """Return whether recording the microphone will make WirePlumber switch the speaker's headset to call mode.

    It will when the microphone and the speaker are one headset's, the headset is not in a call profile yet, and
    nothing records from its microphone yet (anything that did would have had WirePlumber switch it already).
    """
    headset = bluetooth_headset_of(graph, microphone)
    if headset is None or speaker.device_id != headset.id:
        return False
    is_in_call_mode = (headset.active_profile or "").startswith(CALL_PROFILE_PREFIX)
    return not is_in_call_mode and not graph.streams_capturing_from(microphone.id)


def apps_capturing_a_microphone(
    graph: PipeWireGraph, ignored_apps: Iterable[str], own_process_ids: Iterable[int]
) -> list[str]:
    """Return the names of the other applications capturing from any microphone, sorted and each named once.

    Parameters
    ----------
    graph
        The current graph.
    ignored_apps
        Application names that never count, compared case-insensitively.
    own_process_ids
        Process ids of duotape's own recorders.

    Returns
    -------
    list[str]
        The applications that count as a call.
    """
    ignored = tuple(ignored_apps)
    own_ids = set(own_process_ids)
    capturing_apps = {
        stream.application_name
        for node in graph.nodes
        if node.is_microphone
        for stream in foreign_streams(graph.streams_capturing_from(node.id), ignored, own_ids)
    }
    return sorted(capturing_apps, key=str.casefold)


def is_call_in_progress(graph: PipeWireGraph, ignored_apps: Iterable[str], own_process_ids: Iterable[int]) -> bool:
    """Return whether any other application is capturing from any microphone, i.e. a call is probably running."""
    return bool(apps_capturing_a_microphone(graph, ignored_apps, own_process_ids))


def resolve_devices(settings: Settings, *, read_graph: Callable[[], PipeWireGraph]) -> ResolvedDevices:
    """Decide what to record, from the settings and the current defaults; nothing is changed.

    Parameters
    ----------
    settings
        The configured speaker and microphone, or ``"default"``.
    read_graph
        Takes a snapshot of the audio graph.

    Returns
    -------
    ResolvedDevices
        The speaker and microphone to record.

    Raises
    ------
    DeviceResolutionError
        If no usable speaker or microphone exists.
    """
    graph = read_graph()
    speaker, microphone = choose_nodes(graph, settings)
    return ResolvedDevices(
        speaker,
        microphone,
        speaker_is_personal=is_personal_output(graph, speaker),
        recording_switches_the_speakers_headset=_recording_switches_the_speakers_headset(graph, speaker, microphone),
    )
