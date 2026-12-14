from __future__ import annotations

import copy
import dataclasses

import pytest

from conftest import HEADSET_DEVICE_ID
from duotape.audio_devices import (
    DeviceResolutionError,
    choose_nodes,
    is_call_in_progress,
    is_personal_output,
    resolve_devices,
)
from duotape.config import Settings
from duotape.pipewire_graph import AudioNode, PipeWireGraph, parse_pw_dump

VIRTUAL_MICROPHONE_NAME = "easyeffects_source"

BLUEZ_OUTPUT = "bluez_output.AA:BB:CC:DD:EE:FF"
BLUEZ_INPUT = "bluez_input.AA:BB:CC:DD:EE:FF"
LAPTOP_SPEAKER = "alsa_output.pci-0000_00_1f.3-platform-sof_sdw.HiFi__Speaker__sink"


def test_the_default_speaker_and_microphone_are_resolved_without_config(laptop_graph: PipeWireGraph) -> None:
    resolved = resolve_devices(Settings(), read_graph=lambda: laptop_graph)
    assert resolved.speaker.name == laptop_graph.default_sink_name
    assert resolved.microphone.name == laptop_graph.default_source_name


def test_a_headset_in_music_mode_is_recorded_from_its_own_nodes(bluetooth_music_mode_graph: PipeWireGraph) -> None:
    # WirePlumber 0.5 keeps the headset's nodes in both modes, and itself switches the headset to call mode while
    # something records from its microphone (report section 7.1): duotape changes nothing (decision 8).
    resolved = resolve_devices(Settings(), read_graph=lambda: bluetooth_music_mode_graph)
    assert (resolved.speaker.name, resolved.microphone.name) == (BLUEZ_OUTPUT, BLUEZ_INPUT)


def test_listening_on_a_headset_while_speaking_into_the_laptop_keeps_the_laptop_microphone(
    headset_for_listening_graph: PipeWireGraph, laptop_graph: PipeWireGraph
) -> None:
    # duotape used to replace the microphone with the headset's, and drop the headset to call quality with it.
    resolved = resolve_devices(Settings(), read_graph=lambda: headset_for_listening_graph)
    assert resolved.speaker.name == BLUEZ_OUTPUT
    assert resolved.microphone.name == laptop_graph.default_source_name


def test_a_virtual_microphone_that_is_the_systems_is_recorded(virtual_microphone_graph: PipeWireGraph) -> None:
    # A noise-suppressed microphone from EasyEffects used to be "not available", a dead end.
    _speaker, microphone = choose_nodes(virtual_microphone_graph, Settings())
    assert microphone.name == VIRTUAL_MICROPHONE_NAME


def test_a_virtual_microphone_can_be_configured(virtual_microphone_graph: PipeWireGraph, laptop_graph) -> None:
    graph_with_the_laptop_microphone_as_default = dataclasses.replace(
        virtual_microphone_graph, default_source_name=laptop_graph.default_source_name
    )
    _speaker, microphone = choose_nodes(
        graph_with_the_laptop_microphone_as_default, Settings(microphone=VIRTUAL_MICROPHONE_NAME)
    )
    assert microphone.name == VIRTUAL_MICROPHONE_NAME


def test_a_call_on_a_virtual_microphone_is_a_call(virtual_microphone_graph: PipeWireGraph) -> None:
    # The laptop snapshot's own capture is OBS's; ignoring it leaves only the call on the virtual microphone.
    assert is_call_in_progress(virtual_microphone_graph, ignored_apps=("OBS",), own_process_ids=set())


def test_a_speaker_is_not_accepted_as_the_microphone(laptop_graph: PipeWireGraph) -> None:
    speaker_name = str(laptop_graph.default_sink_name)
    with pytest.raises(DeviceResolutionError, match="microphone"):
        choose_nodes(laptop_graph, Settings(microphone=speaker_name))


def test_recording_an_idle_headset_microphone_switches_the_speakers_headset(
    bluetooth_music_mode_graph: PipeWireGraph,
) -> None:
    resolved = resolve_devices(Settings(), read_graph=lambda: bluetooth_music_mode_graph)
    assert resolved.recording_switches_the_speakers_headset


def test_a_headset_microphone_the_call_already_uses_is_not_switched_again(bluetooth_graph: PipeWireGraph) -> None:
    # The call app captures from it, so WirePlumber has already put the headset in call mode.
    resolved = resolve_devices(Settings(), read_graph=lambda: bluetooth_graph)
    assert not resolved.recording_switches_the_speakers_headset


def test_an_idle_headset_already_in_call_mode_is_not_switched(headset_idle_in_call_mode_graph: PipeWireGraph) -> None:
    resolved = resolve_devices(Settings(), read_graph=lambda: headset_idle_in_call_mode_graph)
    assert resolved.microphone.name == BLUEZ_INPUT
    assert not resolved.recording_switches_the_speakers_headset


def test_a_headset_in_music_mode_that_something_records_is_not_switched(bluetooth_objects: list[dict]) -> None:
    # Music mode while an app records the microphone means WirePlumber does not switch it (its autoswitch is off),
    # so duotape's recording does not either.
    objects = copy.deepcopy(bluetooth_objects)
    for item in objects:
        if item.get("id") == HEADSET_DEVICE_ID:
            item["info"]["params"]["Profile"] = [{"index": 1, "name": "a2dp-sink"}]
    resolved = resolve_devices(Settings(), read_graph=lambda: parse_pw_dump(objects))
    assert not resolved.recording_switches_the_speakers_headset


def test_a_laptop_microphone_switches_no_headset(headset_for_listening_graph: PipeWireGraph) -> None:
    resolved = resolve_devices(Settings(), read_graph=lambda: headset_for_listening_graph)
    assert not resolved.recording_switches_the_speakers_headset


def test_switching_a_headset_that_is_not_the_speaker_does_not_touch_the_speaker(
    bluetooth_music_mode_graph: PipeWireGraph,
) -> None:
    settings = Settings(speaker=LAPTOP_SPEAKER)
    resolved = resolve_devices(settings, read_graph=lambda: bluetooth_music_mode_graph)
    assert resolved.microphone.name == BLUEZ_INPUT
    assert not resolved.recording_switches_the_speakers_headset


def test_resolve_fails_without_default_sink(laptop_graph: PipeWireGraph) -> None:
    headless_graph = dataclasses.replace(laptop_graph, default_sink_name=None)
    with pytest.raises(DeviceResolutionError, match="no default speaker"):
        choose_nodes(headless_graph, Settings())


def test_resolve_fails_for_unknown_configured_node(laptop_graph: PipeWireGraph) -> None:
    with pytest.raises(DeviceResolutionError, match="alsa_input.missing"):
        choose_nodes(laptop_graph, Settings(microphone="alsa_input.missing"))


def test_only_headsets_and_headphones_are_personal(bluetooth_graph: PipeWireGraph, laptop_graph: PipeWireGraph) -> None:
    headset_output = bluetooth_graph.node_by_name(BLUEZ_OUTPUT)
    laptop_speaker = next(node for node in laptop_graph.nodes if node.name.endswith("Speaker__sink"))
    laptop_headphones = next(node for node in laptop_graph.nodes if node.name.endswith("Headphones__sink"))
    assert headset_output is not None
    assert is_personal_output(bluetooth_graph, headset_output)
    assert not is_personal_output(laptop_graph, laptop_speaker)
    assert is_personal_output(laptop_graph, laptop_headphones)


def bluetooth_output(
    bluetooth_objects: list[dict], *, form_factor: str, description: str
) -> tuple[PipeWireGraph, AudioNode]:
    """Return the Bluetooth snapshot with its device given another form factor and name, and the device's speaker."""
    objects = copy.deepcopy(bluetooth_objects)
    for item in objects:
        props = item.get("info", {}).get("props", {})
        if item.get("id") == HEADSET_DEVICE_ID:
            props["device.form-factor"] = form_factor
            props["device.description"] = description
        if props.get("node.name") == BLUEZ_OUTPUT:
            props["node.description"] = description
    graph = parse_pw_dump(objects)
    output = graph.node_by_name(BLUEZ_OUTPUT)
    assert output is not None
    return graph, output


@pytest.mark.parametrize("form_factor", ["speaker", "portable", "hifi", "car"])
def test_a_bluetooth_speaker_is_not_headphones(bluetooth_objects: list[dict], form_factor: str) -> None:
    # Every Bluetooth device used to count as headphones, so a Bluetooth speaker got no echo warning.
    graph, output = bluetooth_output(bluetooth_objects, form_factor=form_factor, description="Kitchen Speaker")
    assert not is_personal_output(graph, output)


@pytest.mark.parametrize("form_factor", ["headset", "headphone", "hands-free", "handsfree"])
def test_bluetooth_headphones_and_headsets_are_personal(bluetooth_objects: list[dict], form_factor: str) -> None:
    graph, output = bluetooth_output(bluetooth_objects, form_factor=form_factor, description="Travel Set")
    assert is_personal_output(graph, output)


@pytest.mark.parametrize(("description", "is_personal"), [("Studio Headphones", True), ("Living Room", False)])
def test_a_bluetooth_device_without_a_form_factor_is_judged_by_its_name(
    bluetooth_objects: list[dict], description: str, is_personal: bool
) -> None:
    graph, output = bluetooth_output(bluetooth_objects, form_factor="", description=description)
    assert is_personal_output(graph, output) is is_personal


def test_a_capturing_app_is_a_call_unless_ignored(bluetooth_graph: PipeWireGraph, laptop_graph: PipeWireGraph) -> None:
    # The laptop snapshot was taken while OBS had the laptop mic open, so OBS counts as a capturing app too.
    assert is_call_in_progress(laptop_graph, ignored_apps=(), own_process_ids=set())
    assert not is_call_in_progress(laptop_graph, ignored_apps=("OBS",), own_process_ids=set())
    assert is_call_in_progress(bluetooth_graph, ignored_apps=("OBS",), own_process_ids=set())
    assert not is_call_in_progress(bluetooth_graph, ignored_apps=("OBS",), own_process_ids={4242})
    assert not is_call_in_progress(bluetooth_graph, ignored_apps=("chrome", "obs"), own_process_ids=set())
