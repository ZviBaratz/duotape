from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from duotape.obs_encoder import (
    SOFTWARE_ENCODER,
    VAAPI_ENCODER,
    EncoderChoice,
    choose_video_encoder,
    describe_encoder,
    encodes_h264_with_vaapi,
    list_render_nodes,
)

FIRST_RENDER_NODE = Path("/dev/dri/renderD128")
SECOND_RENDER_NODE = Path("/dev/dri/renderD129")


def test_the_first_render_node_that_encodes_is_chosen() -> None:
    # On a machine with an NVIDIA and an Intel GPU, the NVIDIA node comes first and fails VAAPI H.264.
    working_nodes = {SECOND_RENDER_NODE}
    choice = choose_video_encoder(
        render_nodes=[FIRST_RENDER_NODE, SECOND_RENDER_NODE], can_encode=lambda node: node in working_nodes
    )
    assert choice == EncoderChoice(VAAPI_ENCODER, SECOND_RENDER_NODE)


def test_no_render_node_that_encodes_gives_software_x264() -> None:
    choice = choose_video_encoder(render_nodes=[FIRST_RENDER_NODE], can_encode=lambda _node: False)
    assert choice == EncoderChoice(SOFTWARE_ENCODER, None)
    assert "no GPU passed a test H.264 encode" in describe_encoder(choice)


def test_no_render_node_at_all_gives_software_x264() -> None:
    choice = choose_video_encoder(render_nodes=[], can_encode=lambda _node: True)
    assert choice == EncoderChoice(SOFTWARE_ENCODER, None)


def test_the_gpu_choice_names_its_device() -> None:
    description = describe_encoder(EncoderChoice(VAAPI_ENCODER, FIRST_RENDER_NODE))
    assert "VAAPI" in description and str(FIRST_RENDER_NODE) in description


def finishes_with(returncode: int, commands: list[list[str]]):
    def run(command: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        return subprocess.CompletedProcess(command, returncode, stdout="", stderr="")

    return run


def fails_with(error: Exception):
    def run(*_arguments: object, **_options: object) -> subprocess.CompletedProcess[str]:
        raise error

    return run


def test_a_test_encode_runs_h264_vaapi_on_the_node() -> None:
    commands: list[list[str]] = []
    assert encodes_h264_with_vaapi(FIRST_RENDER_NODE, run=finishes_with(0, commands))
    command = commands[0]
    assert command[0] == "ffmpeg"
    assert str(FIRST_RENDER_NODE) in command and "h264_vaapi" in command


@pytest.mark.parametrize(
    "run",
    [
        finishes_with(1, []),
        fails_with(subprocess.TimeoutExpired("ffmpeg", 10)),  # a driver that hangs
        fails_with(FileNotFoundError("ffmpeg")),
    ],
)
def test_a_failed_test_encode_is_no(run) -> None:
    assert not encodes_h264_with_vaapi(FIRST_RENDER_NODE, run=run)


def make_dri_dir(tmp_path: Path, node_numbers: list[int]) -> Path:
    dri_dir = tmp_path / "dri"
    dri_dir.mkdir()
    for node_number in node_numbers:
        (dri_dir / f"renderD{node_number}").touch()
    return dri_dir


def test_render_nodes_are_named_by_their_stable_pci_path(tmp_path: Path) -> None:
    # renderD numbers follow the order the drivers load, which can change between boots on a two-GPU machine.
    dri_dir = make_dri_dir(tmp_path, [128, 129])
    by_path_dir = dri_dir / "by-path"
    by_path_dir.mkdir()
    (by_path_dir / "pci-0000:01:00.0-render").symlink_to("../renderD128")
    (by_path_dir / "pci-0000:00:02.0-render").symlink_to("../renderD129")
    (by_path_dir / "pci-0000:00:02.0-card").symlink_to("../card1")
    assert list_render_nodes(dri_dir) == [
        by_path_dir / "pci-0000:01:00.0-render",
        by_path_dir / "pci-0000:00:02.0-render",
    ]


def test_a_render_node_without_a_stable_path_keeps_its_own(tmp_path: Path) -> None:
    dri_dir = make_dri_dir(tmp_path, [130, 128])
    by_path_dir = dri_dir / "by-path"
    by_path_dir.mkdir()
    (by_path_dir / "pci-0000:00:02.0-render").symlink_to("../renderD128")
    assert list_render_nodes(dri_dir) == [by_path_dir / "pci-0000:00:02.0-render", dri_dir / "renderD130"]


def test_without_stable_paths_the_render_nodes_are_listed_by_number(tmp_path: Path) -> None:
    dri_dir = make_dri_dir(tmp_path, [129, 128])
    assert list_render_nodes(dri_dir) == [dri_dir / "renderD128", dri_dir / "renderD129"]
