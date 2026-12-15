"""The command line's parser: its language codes, its commands and its help."""

from __future__ import annotations

import argparse

import pytest

from duotape.cli import main
from duotape.cli_parser import TRANSCRIBE_USAGE, build_parser
from duotape.runtime_paths import RuntimePaths
from test_cli import FakeSystem, help_text_of

# Each runtime folder here has its OBS folder too, as ``runtime_paths`` makes it in a session.
pytestmark = pytest.mark.usefixtures("runtime_obs_dir")


@pytest.mark.parametrize("command_name", ["start", "transcribe"])
def test_a_language_that_is_not_a_language_code_is_refused_before_anything_runs(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str], command_name: str
) -> None:
    system = FakeSystem(paths)
    recording_argument = ["/r/x.mka"] if command_name == "transcribe" else []
    with pytest.raises(SystemExit) as exit_info:
        main([command_name, *recording_argument, "--language", "en-US"], system.dependencies())
    assert exit_info.value.code == 2
    assert system.started == []
    assert "language code" in capsys.readouterr().err


def test_the_hidden_desktop_entry_command_is_gone(paths: RuntimePaths) -> None:
    # install-desktop renders the entry itself now.
    with pytest.raises(SystemExit) as exit_info:
        main(["_desktop-entry", "--template", "x", "--launcher", "y"], FakeSystem(paths).dependencies())
    assert exit_info.value.code == 2


def test_transcribe_help_names_the_three_accepted_layouts(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    with pytest.raises(SystemExit) as exit_info:
        main(["transcribe", "--help"], FakeSystem(paths).dependencies())
    assert exit_info.value.code == 0
    help_text = " ".join(capsys.readouterr().out.split())
    assert "two mono streams" in help_text
    assert "OBS recording" in help_text
    assert "stereo file: left = the other side, right = you" in help_text


def test_transcribe_help_shows_the_recording_as_required(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    help_text = help_text_of(["transcribe", "--help"], paths, capsys)
    assert "[recording]" not in help_text
    assert "[RECORDING]" not in help_text
    assert "[--notify] RECORDING" in help_text
    assert "duotape's .mka, an OBS recording, or a stereo file" in help_text


def test_transcribe_usage_matches_what_argparse_builds_from_the_options() -> None:
    """``TRANSCRIBE_USAGE`` is written out by hand, so it must follow the parser's options (``usage:`` removed)."""
    root_parser = build_parser()
    subcommands_action = next(
        action for action in root_parser._actions if isinstance(action, argparse._SubParsersAction)
    )
    transcribe_parser = subcommands_action.choices["transcribe"]
    transcribe_parser.usage = None  # argparse then builds the usage from the options, as without the override
    transcribe_parser.color = (
        False  # Python 3.14 colours the usage under FORCE_COLOR; escape codes would break the compare
    )
    generated_usage = " ".join(transcribe_parser.format_usage().removeprefix("usage:").split())
    # The only difference is meant: the recording is optional to the parser (the units pass --job) but required to you.
    expected_usage = " ".join(TRANSCRIBE_USAGE.split()).replace("RECORDING", "[RECORDING]")
    assert generated_usage == expected_usage


def test_uninstall_help_says_what_it_keeps(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    help_text = help_text_of(["uninstall-desktop", "--help"], paths, capsys)
    assert "the launcher entry, the icons, the OBS control script and the GNOME shortcut" in help_text
    assert "the config and OBS's profile only when asked; recordings never" in help_text


def test_top_level_help_points_to_doctor_and_the_readme(
    paths: RuntimePaths, capsys: pytest.CaptureFixture[str]
) -> None:
    help_text = help_text_of(["--help"], paths, capsys)
    assert "First run 'duotape doctor'." in help_text
    assert "Documentation: https://github.com/ZviBaratz/duotape#readme" in help_text


def test_stop_help_says_when_wait_exits_1(paths: RuntimePaths, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        main(["stop", "--help"], FakeSystem(paths).dependencies())
    help_text = " ".join(capsys.readouterr().out.split())
    expected_wait_help = (
        "exit 1 if the recording failed, was discarded with something left behind, or is still saving after 180 s"
    )
    assert expected_wait_help in help_text
