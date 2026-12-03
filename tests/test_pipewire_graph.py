from __future__ import annotations

import json
from pathlib import Path

import pytest

from duotape.pipewire_graph import PipeWireGraph, parse_pw_dump

FIXTURES_DIR = Path(__file__).parent / "fixtures"
BLUEZ_OUTPUT = "bluez_output.AA:BB:CC:DD:EE:FF"
BLUEZ_INPUT = "bluez_input.AA:BB:CC:DD:EE:FF"


def load_fixture(name: str) -> list[dict]:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


@pytest.fixture
def laptop_graph() -> PipeWireGraph:
    return parse_pw_dump(load_fixture("pw_dump_laptop.json"))


@pytest.fixture
def bluetooth_graph() -> PipeWireGraph:
    return parse_pw_dump(load_fixture("pw_dump_bluetooth_call.json"))


def test_defaults_parsed(laptop_graph: PipeWireGraph) -> None:
    assert laptop_graph.default_sink_name and laptop_graph.default_source_name
    default_sink = laptop_graph.node_by_name(laptop_graph.default_sink_name)
    default_source = laptop_graph.node_by_name(laptop_graph.default_source_name)
    assert default_sink is not None and default_sink.media_class == "Audio/Sink"
    assert default_source is not None and default_source.media_class == "Audio/Source"


def test_bluetooth_device(bluetooth_graph: PipeWireGraph) -> None:
    headset_output = bluetooth_graph.node_by_name(BLUEZ_OUTPUT)
    assert headset_output is not None and headset_output.device_id is not None
    headset = bluetooth_graph.device_by_id(headset_output.device_id)
    assert headset is not None
    assert headset.is_bluetooth
    assert headset.form_factor == "headset"


def test_streams_capturing_from_mic(bluetooth_graph: PipeWireGraph) -> None:
    headset_microphone = bluetooth_graph.node_by_name(BLUEZ_INPUT)
    assert headset_microphone is not None
    capturing_streams = bluetooth_graph.streams_capturing_from(headset_microphone.id)
    assert [stream.process_id for stream in capturing_streams] == [4242]
    assert capturing_streams[0].application_name == "Chrome"


def test_streams_playing_to_sink(bluetooth_graph: PipeWireGraph) -> None:
    headset_output = bluetooth_graph.node_by_name(BLUEZ_OUTPUT)
    assert headset_output is not None
    playing_streams = bluetooth_graph.streams_playing_to(headset_output.id)
    assert len(playing_streams) == 1
    assert playing_streams[0].media_class == "Stream/Output/Audio"


def test_laptop_device_is_not_bluetooth(laptop_graph: PipeWireGraph) -> None:
    assert laptop_graph.devices and not any(device.is_bluetooth for device in laptop_graph.devices)


def test_unknown_objects_ignored() -> None:
    graph = parse_pw_dump([{"id": 1, "type": "PipeWire:Interface:Module", "info": {"props": {}}}])
    assert graph.nodes == [] and graph.default_sink_name is None


def test_default_metadata_value_as_json_string() -> None:
    metadata = {
        "id": 42,
        "type": "PipeWire:Interface:Metadata",
        "props": {"metadata.name": "default"},
        "metadata": [{"subject": 0, "key": "default.audio.sink", "value": '{"name": "sink.a"}'}],
    }
    assert parse_pw_dump([metadata]).default_sink_name == "sink.a"
