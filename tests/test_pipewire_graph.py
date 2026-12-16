from __future__ import annotations

from typing import Any

import pytest

from duotape.pipewire_graph import (
    DEVICE_TYPE,
    LINK_TYPE,
    METADATA_TYPE,
    NODE_TYPE,
    AudioDevice,
    AudioNode,
    PipeWireGraph,
    StreamNode,
    parse_pw_dump,
)

BLUEZ_OUTPUT = "bluez_output.AA:BB:CC:DD:EE:FF"
BLUEZ_INPUT = "bluez_input.AA:BB:CC:DD:EE:FF"


def test_the_default_sink_and_source_are_parsed_as_audio_nodes(laptop_graph: PipeWireGraph) -> None:
    assert laptop_graph.default_sink_name and laptop_graph.default_source_name
    default_sink = laptop_graph.node_by_name(laptop_graph.default_sink_name)
    default_source = laptop_graph.node_by_name(laptop_graph.default_source_name)
    assert default_sink is not None and default_sink.media_class == "Audio/Sink"
    assert default_source is not None and default_source.media_class == "Audio/Source"


def test_a_bluetooth_output_belongs_to_a_bluetooth_headset_device(bluetooth_graph: PipeWireGraph) -> None:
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


def test_unknown_pipewire_objects_are_ignored() -> None:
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


# The whole graph each fixture parses to, field for field, in the order the dump gives its objects.
LAPTOP_CARD_ID = 53
LAPTOP_NODE_PREFIX = "pci-0000_00_1f.3-platform-sof_sdw.HiFi__"
LAPTOP_DESCRIPTION_PREFIX = "Core Ultra 200V Series Processors HD Audio"
LAPTOP_SPEAKER_NAME = f"alsa_output.{LAPTOP_NODE_PREFIX}Speaker__sink"
LAPTOP_MICROPHONE_NAME = f"alsa_input.{LAPTOP_NODE_PREFIX}Mic__source"
LAPTOP_NODES = [
    AudioNode(64, LAPTOP_SPEAKER_NAME, f"{LAPTOP_DESCRIPTION_PREFIX} Speaker", "Audio/Sink", LAPTOP_CARD_ID),
    AudioNode(
        65,
        f"alsa_output.{LAPTOP_NODE_PREFIX}Headphones__sink",
        f"{LAPTOP_DESCRIPTION_PREFIX} Headphones",
        "Audio/Sink",
        LAPTOP_CARD_ID,
    ),
    *(
        AudioNode(
            node_id,
            f"alsa_output.{LAPTOP_NODE_PREFIX}HDMI{output_number}__sink",
            f"{LAPTOP_DESCRIPTION_PREFIX} HDMI / DisplayPort {output_number} Output",
            "Audio/Sink",
            LAPTOP_CARD_ID,
        )
        for node_id, output_number in ((66, 1), (67, 2), (68, 3))
    ),
    AudioNode(
        69, LAPTOP_MICROPHONE_NAME, f"{LAPTOP_DESCRIPTION_PREFIX} Digital Microphone", "Audio/Source", LAPTOP_CARD_ID
    ),
    AudioNode(
        70,
        f"alsa_input.{LAPTOP_NODE_PREFIX}Headset__source",
        f"{LAPTOP_DESCRIPTION_PREFIX} Headset Microphone",
        "Audio/Source",
        LAPTOP_CARD_ID,
    ),
]
OBS_PROCESS_ID = 3976631
LAPTOP_STREAMS = [
    StreamNode(136, "Stream/Input/Audio", "OBS", OBS_PROCESS_ID),
    StreamNode(150, "Stream/Input/Audio", "OBS", OBS_PROCESS_ID),
]
LAPTOP_CARD = AudioDevice(
    LAPTOP_CARD_ID, "alsa_card.pci-0000_00_1f.3-platform-sof_sdw", LAPTOP_DESCRIPTION_PREFIX, "alsa", "", "HiFi"
)
# Each OBS capture is linked twice, once per channel.
LAPTOP_LINKS = [(64, 136), (64, 136), (69, 150), (69, 150)]
HEADSET_ID = 200
CHROME_PROCESS_ID = 4242


def test_the_laptop_dump_parses_to_its_whole_graph(laptop_graph: PipeWireGraph) -> None:
    assert laptop_graph == PipeWireGraph(
        nodes=LAPTOP_NODES,
        streams=LAPTOP_STREAMS,
        devices=[LAPTOP_CARD],
        links=LAPTOP_LINKS,
        default_sink_name=LAPTOP_SPEAKER_NAME,
        default_source_name=LAPTOP_MICROPHONE_NAME,
    )


def test_the_bluetooth_call_dump_parses_to_its_whole_graph(bluetooth_graph: PipeWireGraph) -> None:
    assert bluetooth_graph == PipeWireGraph(
        nodes=[
            *LAPTOP_NODES,
            AudioNode(201, BLUEZ_OUTPUT, "Test Headphones", "Audio/Sink", HEADSET_ID),
            AudioNode(202, BLUEZ_INPUT, "Test Headphones", "Audio/Source", HEADSET_ID),
        ],
        streams=[
            *LAPTOP_STREAMS,
            StreamNode(210, "Stream/Input/Audio", "Chrome", CHROME_PROCESS_ID),
            StreamNode(211, "Stream/Output/Audio", "Chrome", CHROME_PROCESS_ID),
        ],
        devices=[
            LAPTOP_CARD,
            AudioDevice(
                HEADSET_ID, "bluez_card.AA_BB_CC_DD_EE_FF", "Test Headphones", "bluez5", "headset", "headset-head-unit"
            ),
        ],
        links=[*LAPTOP_LINKS, (202, 210), (211, 201)],
        default_sink_name=BLUEZ_OUTPUT,
        default_source_name=BLUEZ_INPUT,
    )


def default_metadata(entries: list[dict[str, Any]], metadata_name: str = "default") -> dict[str, Any]:
    """Return a metadata object of ``pw-dump`` named ``metadata_name``, holding ``entries``."""
    return {"id": 42, "type": METADATA_TYPE, "props": {"metadata.name": metadata_name}, "metadata": entries}


def default_sink_entry(value: Any) -> dict[str, Any]:
    """Return a metadata entry that names the default sink with ``value``."""
    return {"subject": 0, "key": "default.audio.sink", "value": value}


def test_a_later_default_wins_even_when_its_value_is_unreadable() -> None:
    readable_then_unreadable = default_metadata([default_sink_entry({"name": "sink.a"}), default_sink_entry("{oops")])
    assert parse_pw_dump([readable_then_unreadable]).default_sink_name is None
    unreadable_then_readable = default_metadata([default_sink_entry("{oops"), default_sink_entry({"name": "sink.b"})])
    assert parse_pw_dump([unreadable_then_readable]).default_sink_name == "sink.b"
    later_object = default_metadata([default_sink_entry(["not", "an", "object"])])
    assert parse_pw_dump([readable_then_unreadable, unreadable_then_readable, later_object]).default_sink_name is None


def test_metadata_other_than_the_default_names_no_default() -> None:
    settings_metadata = default_metadata([default_sink_entry({"name": "sink.a"})], metadata_name="settings")
    graph = parse_pw_dump([settings_metadata])
    assert graph.default_sink_name is None and graph.default_source_name is None
    entries_in_info = {"id": 42, "type": METADATA_TYPE, "info": {"props": {"metadata.name": "default"}}}
    assert parse_pw_dump([entries_in_info, settings_metadata]).default_sink_name is None


def test_a_link_counts_only_with_both_node_ids() -> None:
    links = [
        {"id": 1, "type": LINK_TYPE, "info": {"output-node-id": 64}},
        {"id": 2, "type": LINK_TYPE, "info": {"output-node-id": "64", "input-node-id": None}},
        {"id": 3, "type": LINK_TYPE, "info": {"output-node-id": "64", "input-node-id": "136"}},
        {"id": 4, "type": LINK_TYPE},
        {"type": LINK_TYPE, "info": {"output-node-id": 69, "input-node-id": 150}},
    ]
    assert parse_pw_dump(links).links == [(64, 136), (69, 150)]


def test_only_audio_devices_and_audio_nodes_are_kept() -> None:
    video_device = {"type": DEVICE_TYPE, "info": {"props": {"media.class": "Video/Device"}}}
    unclassed_device = {"type": DEVICE_TYPE, "info": {"props": {"device.name": "midi"}}}
    video_node = {"type": NODE_TYPE, "info": {"props": {"media.class": "Video/Source"}}}
    midi_node = {"type": NODE_TYPE, "info": {"props": {"media.class": "Midi/Bridge"}}}
    without_info = {"id": 5, "type": NODE_TYPE, "info": None}
    graph = parse_pw_dump([video_device, unclassed_device, video_node, midi_node, without_info])
    assert graph == PipeWireGraph()


def test_an_audio_device_without_params_has_no_active_profile() -> None:
    device = {"id": 7, "type": DEVICE_TYPE, "info": {"props": {"media.class": "Audio/Device"}, "params": None}}
    assert parse_pw_dump([device]).devices == [AudioDevice(7, "", "", "", "", None)]


def test_a_node_with_an_unreadable_device_or_process_id_keeps_none() -> None:
    sink = {"id": 8, "type": NODE_TYPE, "info": {"props": {"media.class": "Audio/Sink", "device.id": "card"}}}
    stream_props = {"media.class": "Stream/Output/Audio", "application.process.id": None}
    stream = {"id": 9, "type": NODE_TYPE, "info": {"props": stream_props}}
    graph = parse_pw_dump([sink, stream])
    assert graph.nodes == [AudioNode(8, "", "", "Audio/Sink", None)]
    assert graph.streams == [StreamNode(9, "Stream/Output/Audio", "", None)]


@pytest.mark.parametrize(
    "item_without_an_id",
    [
        {"type": DEVICE_TYPE, "info": {"props": {"media.class": "Audio/Device"}}},
        {"type": NODE_TYPE, "info": {"props": {"media.class": "Audio/Source/Virtual"}}},
        {"type": NODE_TYPE, "info": {"props": {"media.class": "Stream/Input/Audio"}}},
    ],
)
def test_an_object_that_is_kept_must_have_an_id(item_without_an_id: dict[str, Any]) -> None:
    with pytest.raises(KeyError, match="id"):
        parse_pw_dump([item_without_an_id])
