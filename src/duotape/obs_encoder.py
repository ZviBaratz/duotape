"""Choosing the H.264 encoder for OBS's Meeting profile by trying it, not by a file existing.

A render node (``/dev/dri/renderD*``) exists on NVIDIA-only and multi-GPU machines too, where VAAPI H.264 may fail,
and a failed encoder made every video start fall back to audio. So ``setup-obs`` runs a 0.1 s VAAPI H.264 encode
with ffmpeg on each render node in turn, and writes the first that works into the profile. ffmpeg and OBS's VAAPI
encoder reach the GPU through the same driver (libva), so the test is a fair proxy, though not a proof. With no
node that works, OBS's software x264 is used; 1080p30 at 6 Mbit/s is light for a current CPU.
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

VAAPI_ENCODER = "ffmpeg_vaapi_tex"
SOFTWARE_ENCODER = "obs_x264"
DRI_DIR = Path("/dev/dri")
RENDER_NODE_GLOB = "renderD*"
# udev's links to each node by its PCI address, which stay the same across boots; OBS lists GPUs by these too.
STABLE_PATHS_DIR_NAME = "by-path"
STABLE_RENDER_LINK_GLOB = "*-render"
RENDER_NODE_NUMBER_PATTERN = re.compile(r"(\d+)$")
TEST_ENCODE_TIMEOUT_S = 10
TEST_ENCODE_SOURCE = "testsrc=duration=0.1:size=640x360:rate=30"
# How `setup-obs` and `doctor` describe the encoder a profile records with.
SOFTWARE_ENCODER_DESCRIPTION = "software x264, as no GPU passed a test H.264 encode"
DEFAULT_DEVICE_VAAPI_DESCRIPTION = (
    "GPU H.264 (VAAPI on OBS's default device); run 'duotape setup-obs' again to test the GPUs"
)

RunCommand = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class EncoderChoice:
    """The encoder the Meeting profile records with.

    Attributes
    ----------
    encoder
        OBS's encoder id: ``ffmpeg_vaapi_tex`` (the GPU) or ``obs_x264`` (software).
    vaapi_device
        The render node the GPU encoder uses; None for software x264, and for a profile written before duotape
        tested the GPUs (OBS then uses its default node).
    """

    encoder: str
    vaapi_device: Path | None


def list_render_nodes(dri_dir: Path = DRI_DIR) -> list[Path]:
    """Return the GPU render nodes in kernel order (renderD128 first), each by its stable PCI path when it has one.

    The ``renderD`` numbers follow the order the drivers load, which can change between boots on a machine with two
    GPUs, so the profile names a node by ``by-path/pci-…-render`` instead.
    """

    def node_number(node: Path) -> int:
        number_match = RENDER_NODE_NUMBER_PATTERN.search(node.name)
        return int(number_match.group(1)) if number_match else 0

    stable_link_by_node_name: dict[str, Path] = {}
    for stable_link in sorted((dri_dir / STABLE_PATHS_DIR_NAME).glob(STABLE_RENDER_LINK_GLOB)):
        stable_link_by_node_name.setdefault(stable_link.resolve().name, stable_link)
    render_nodes = sorted(dri_dir.glob(RENDER_NODE_GLOB), key=node_number)
    return [stable_link_by_node_name.get(render_node.name, render_node) for render_node in render_nodes]


def build_test_encode_command(render_node: Path) -> list[str]:
    """Return the ffmpeg command that encodes a short test picture with VAAPI H.264 on one render node."""
    return [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin",
        "-vaapi_device", str(render_node),
        "-f", "lavfi", "-i", TEST_ENCODE_SOURCE,
        "-vf", "format=nv12,hwupload", "-c:v", "h264_vaapi",
        "-f", "null", "-",
    ]  # fmt: skip


def encodes_h264_with_vaapi(render_node: Path, run: RunCommand = subprocess.run) -> bool:
    """Return whether a test VAAPI H.264 encode on this render node succeeds within its time limit."""
    try:
        finished = run(
            build_test_encode_command(render_node),
            capture_output=True,
            text=True,
            timeout=TEST_ENCODE_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return finished.returncode == 0


def choose_video_encoder(
    render_nodes: Sequence[Path] | None = None, can_encode: Callable[[Path], bool] = encodes_h264_with_vaapi
) -> EncoderChoice:
    """Return the GPU encoder on the first render node that passes a test encode, else software x264.

    Parameters
    ----------
    render_nodes
        The render nodes to try, in order (the machine's, by default).
    can_encode
        Runs the test encode on one node.

    Returns
    -------
    EncoderChoice
        The encoder, and the render node for the GPU one.
    """
    nodes_to_try = list_render_nodes() if render_nodes is None else render_nodes
    for render_node in nodes_to_try:
        if can_encode(render_node):
            return EncoderChoice(VAAPI_ENCODER, render_node)
    return EncoderChoice(SOFTWARE_ENCODER, None)


def describe_encoder(choice: EncoderChoice) -> str:
    """Return which encoder a profile records with, and why, in words for ``setup-obs`` and ``doctor``."""
    if choice.encoder == SOFTWARE_ENCODER:
        return SOFTWARE_ENCODER_DESCRIPTION
    if choice.encoder != VAAPI_ENCODER:
        return f"{choice.encoder}, set in OBS"
    if choice.vaapi_device is None:
        return DEFAULT_DEVICE_VAAPI_DESCRIPTION
    return f"GPU H.264 (VAAPI on {choice.vaapi_device}), which passed a test encode"
