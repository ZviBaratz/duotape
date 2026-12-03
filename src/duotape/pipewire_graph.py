"""A read-only snapshot of the PipeWire audio graph, parsed from ``pw-dump``.

Devices are told apart by ``device.api`` and ``device.form-factor``, and their active profile is read from the
``Profile`` param; nodes are told apart by ``device.id`` and ``media.class``.
"""

from __future__ import annotations

import json
import subprocess
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

DEVICE_TYPE = "PipeWire:Interface:Device"
NODE_TYPE = "PipeWire:Interface:Node"
LINK_TYPE = "PipeWire:Interface:Link"
METADATA_TYPE = "PipeWire:Interface:Metadata"
DEFAULT_METADATA_NAME = "default"
DEFAULT_SINK_KEY = "default.audio.sink"
DEFAULT_SOURCE_KEY = "default.audio.source"
SINK_CLASS = "Audio/Sink"
SOURCE_CLASS = "Audio/Source"
# A source a filter provides, such as EasyEffects' processed microphone or a remapped source.
VIRTUAL_SOURCE_CLASS = "Audio/Source/Virtual"
MICROPHONE_CLASSES = (SOURCE_CLASS, VIRTUAL_SOURCE_CLASS)
DEVICE_MEDIA_CLASSES = (SINK_CLASS, *MICROPHONE_CLASSES)
CAPTURE_STREAM_CLASS = "Stream/Input/Audio"
PLAYBACK_STREAM_CLASS = "Stream/Output/Audio"
BLUETOOTH_API = "bluez5"
PW_DUMP_TIMEOUT_S = 10


class PipeWireError(RuntimeError):
    """Raised when a PipeWire tool fails or prints something unreadable."""


@dataclass(frozen=True)
class AudioNode:
    """A sink (speaker) or source (microphone) node."""

    id: int
    name: str
    description: str
    media_class: str
    device_id: int | None

    @property
    def is_speaker(self) -> bool:
        """Whether the node is a sink, whose monitor carries what it plays."""
        return self.media_class == SINK_CLASS

    @property
    def is_microphone(self) -> bool:
        """Whether the node is a source, a device's own or a virtual one."""
        return self.media_class in MICROPHONE_CLASSES


@dataclass(frozen=True)
class StreamNode:
    """An application's playback or capture stream."""

    id: int
    media_class: str
    application_name: str
    process_id: int | None


@dataclass(frozen=True)
class AudioDevice:
    """A sound card or headset."""

    id: int
    name: str
    description: str
    api: str
    form_factor: str
    active_profile: str | None = None

    @property
    def is_bluetooth(self) -> bool:
        """Whether the device is connected over Bluetooth."""
        return self.api == BLUETOOTH_API


@dataclass(frozen=True)
class PipeWireGraph:
    """The audio devices, nodes, application streams and links at one moment."""

    nodes: list[AudioNode] = field(default_factory=list)
    streams: list[StreamNode] = field(default_factory=list)
    devices: list[AudioDevice] = field(default_factory=list)
    links: list[tuple[int, int]] = field(default_factory=list)
    default_sink_name: str | None = None
    default_source_name: str | None = None

    def node_by_name(self, name: str) -> AudioNode | None:
        """Return the sink or source with this ``node.name``, if present."""
        return next((node for node in self.nodes if node.name == name), None)

    def device_by_id(self, device_id: int) -> AudioDevice | None:
        """Return the device with this object id, if present."""
        return next((device for device in self.devices if device.id == device_id), None)

    def streams_capturing_from(self, node_id: int) -> list[StreamNode]:
        """Return the application capture streams linked from a node (a microphone, or a speaker's monitor)."""
        linked_ids = {input_id for output_id, input_id in self.links if output_id == node_id}
        return [
            stream for stream in self.streams if stream.id in linked_ids and stream.media_class == CAPTURE_STREAM_CLASS
        ]

    def streams_playing_to(self, node_id: int) -> list[StreamNode]:
        """Return the application playback streams linked into a node (a speaker)."""
        linked_ids = {output_id for output_id, input_id in self.links if input_id == node_id}
        return [
            stream for stream in self.streams if stream.id in linked_ids and stream.media_class == PLAYBACK_STREAM_CLASS
        ]


def _optional_int(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _read_default_name(value: Any) -> str | None:
    """Read a ``default.audio.*`` metadata value, which pw-dump prints as a JSON object or a JSON string."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return value.get("name") if isinstance(value, Mapping) else None


def _parse_device(item: Mapping[str, Any]) -> AudioDevice:
    info = item.get("info", {})
    props = info.get("props", {})
    active_profiles = (info.get("params") or {}).get("Profile") or []
    return AudioDevice(
        id=item["id"],
        name=props.get("device.name", ""),
        description=props.get("device.description", ""),
        api=props.get("device.api", ""),
        form_factor=props.get("device.form-factor", ""),
        active_profile=active_profiles[0].get("name") if active_profiles else None,
    )


def parse_pw_dump(objects: Iterable[Mapping[str, Any]]) -> PipeWireGraph:
    """Build a graph snapshot from ``pw-dump`` output.

    Parameters
    ----------
    objects
        The JSON array ``pw-dump`` prints. Objects of other types are ignored.

    Returns
    -------
    PipeWireGraph
        The audio part of the graph.
    """
    graph = PipeWireGraph()
    default_sink_name: str | None = None
    default_source_name: str | None = None
    for item in objects:
        object_type = item.get("type")
        info = item.get("info") or {}
        props = info.get("props", {})
        media_class = props.get("media.class", "")
        if object_type == DEVICE_TYPE and props.get("media.class") == "Audio/Device":
            graph.devices.append(_parse_device(item))
        elif object_type == NODE_TYPE and media_class in DEVICE_MEDIA_CLASSES:
            graph.nodes.append(
                AudioNode(
                    id=item["id"],
                    name=props.get("node.name", ""),
                    description=props.get("node.description", ""),
                    media_class=media_class,
                    device_id=_optional_int(props.get("device.id")),
                )
            )
        elif object_type == NODE_TYPE and media_class in (CAPTURE_STREAM_CLASS, PLAYBACK_STREAM_CLASS):
            graph.streams.append(
                StreamNode(
                    id=item["id"],
                    media_class=media_class,
                    application_name=props.get("application.name", ""),
                    process_id=_optional_int(props.get("application.process.id")),
                )
            )
        elif object_type == LINK_TYPE:
            output_node_id = _optional_int(info.get("output-node-id"))
            input_node_id = _optional_int(info.get("input-node-id"))
            if output_node_id is not None and input_node_id is not None:
                graph.links.append((output_node_id, input_node_id))
        elif object_type == METADATA_TYPE and item.get("props", {}).get("metadata.name") == DEFAULT_METADATA_NAME:
            for entry in item.get("metadata") or []:
                if entry.get("key") == DEFAULT_SINK_KEY:
                    default_sink_name = _read_default_name(entry.get("value"))
                elif entry.get("key") == DEFAULT_SOURCE_KEY:
                    default_source_name = _read_default_name(entry.get("value"))
    return PipeWireGraph(
        nodes=graph.nodes,
        streams=graph.streams,
        devices=graph.devices,
        links=graph.links,
        default_sink_name=default_sink_name,
        default_source_name=default_source_name,
    )


def foreign_streams(
    streams: Iterable[StreamNode], ignored_apps: Iterable[str], own_process_ids: Iterable[int]
) -> list[StreamNode]:
    """Return the streams that belong to other applications.

    Parameters
    ----------
    streams
        Candidate streams.
    ignored_apps
        Application names to leave out, compared case-insensitively (e.g. an always-on voice typer).
    own_process_ids
        Process ids of duotape's own recorders, whose streams never count.

    Returns
    -------
    list[StreamNode]
        The streams of other, non-ignored applications.
    """
    ignored_names = {name.casefold() for name in ignored_apps}
    own_ids = set(own_process_ids)
    return [
        stream
        for stream in streams
        if stream.process_id not in own_ids and stream.application_name.casefold() not in ignored_names
    ]


def read_graph() -> PipeWireGraph:
    """Take a snapshot of the live PipeWire graph.

    Returns
    -------
    PipeWireGraph
        The current audio graph.

    Raises
    ------
    PipeWireError
        If ``pw-dump`` is missing, fails, times out or prints invalid JSON.
    """
    try:
        dump = subprocess.run(["pw-dump"], capture_output=True, text=True, check=True, timeout=PW_DUMP_TIMEOUT_S)
    except FileNotFoundError as err:
        raise PipeWireError("pw-dump is not installed") from err
    except subprocess.CalledProcessError as err:
        raise PipeWireError(f"pw-dump failed: {err.stderr.strip()}") from err
    except subprocess.TimeoutExpired as err:
        raise PipeWireError(f"pw-dump did not answer within {PW_DUMP_TIMEOUT_S} s") from err
    try:
        objects = json.loads(dump.stdout)
    except json.JSONDecodeError as err:
        raise PipeWireError(f"pw-dump printed invalid JSON: {err}") from err
    return parse_pw_dump(objects)
