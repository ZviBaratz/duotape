"""The ``duotape`` command line's parser: its commands, their options and their help."""

from __future__ import annotations

import argparse
from pathlib import Path

from duotape import __version__
from duotape.config import AUDIO_MODE, RECORDING_MODES, VIDEO_MODE, is_language_code
from duotape.session_wait import STOP_WAIT_LIMIT_S

STOP_WAIT_HELP = (
    "return only once the files are saved; exit 1 if the recording failed, was discarded with something left "
    f"behind, or is still saving after {STOP_WAIT_LIMIT_S} s"
)
GNOME_SHORTCUT_ACTIONS = ("install", "check", "uninstall")
TRANSCRIBE_DESCRIPTION = (
    "Transcribe a recording locally, each speaker from their own audio. It reads duotape's .mka (two mono streams: "
    "the other side and you), an OBS recording from duotape's profile (track 2 = you, track 3 = the other side), or "
    "a stereo file: left = the other side, right = you."
)
# Written out because argparse would show the optional recording as [RECORDING]; ``--job`` (hidden) replaces it in
# the units, and the hidden ``--wait-for-call-end`` stays out. ``test_cli_parser.py`` checks it against the parser.
TRANSCRIBE_USAGE = "duotape transcribe [-h] [--language LANGUAGE] [--output OUTPUT] [--notify] RECORDING"
TRANSCRIBE_RECORDING_HELP = "duotape's .mka, an OBS recording, or a stereo file"
TRAY_HELP = "put duotape in the tray (start its icon), or say where it is if it is there already"
DISCARD_HELP = "delete the recording that is running, after asking (the audio and any screen video; nothing is saved)"
TOP_LEVEL_EPILOG = "First run 'duotape doctor'. Documentation: https://github.com/ZviBaratz/duotape#readme"
UNINSTALL_DESKTOP_HELP = (
    "remove the launcher entry, the icons, the OBS control script and the GNOME shortcut "
    "(the config and OBS's profile only when asked; recordings never)"
)


def language_code_argument(value: str) -> str:
    """Return ``value`` if it is a language code; argparse turns the error into a usage message."""
    if not is_language_code(value):
        raise argparse.ArgumentTypeError(f"{value!r} is not a language code such as en or de")
    return value


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    parser = argparse.ArgumentParser(
        prog="duotape", description="Start-anytime local meeting recorder.", epilog=TOP_LEVEL_EPILOG
    )
    parser.add_argument("--version", action="version", version=f"duotape {__version__}")
    parser.add_argument("--print-default-config", action="store_true", help="print a commented config file and exit")
    subcommands = parser.add_subparsers(dest="command", metavar="COMMAND")
    subcommands.add_parser("toggle", help="start a recording, or stop the one that is running")
    start_parser = subcommands.add_parser("start", help="start a recording")
    _add_recording_options(start_parser)
    # What the launcher's menu entries add: the recording also leaves duotape in the tray (``[launcher] stay_in_tray``).
    start_parser.add_argument("--from-launcher", action="store_true", help=argparse.SUPPRESS)
    stop_parser = subcommands.add_parser("stop", help="stop the recording and save it")
    stop_parser.add_argument("--wait", action="store_true", help=STOP_WAIT_HELP)
    stop_parser.add_argument("--no-transcribe", action="store_true", help="skip the transcript this time")
    discard_parser = subcommands.add_parser("discard", help=DISCARD_HELP)
    discard_parser.add_argument("--yes", "-y", action="store_true", help="do not ask first")
    status_parser = subcommands.add_parser("status", help="show whether a recording is running")
    status_parser.add_argument("--json", action="store_true", help="print the status as JSON (for status bars)")
    transcribe_parser = subcommands.add_parser(
        "transcribe",
        help="transcribe a recording locally",
        description=TRANSCRIBE_DESCRIPTION,
        usage=TRANSCRIBE_USAGE,
    )
    # Optional only for the units, which pass --job instead; for a person it is required (see TRANSCRIBE_USAGE).
    transcribe_parser.add_argument(
        "recording", type=Path, nargs="?", metavar="RECORDING", help=TRANSCRIBE_RECORDING_HELP
    )
    # The session's transcription unit passes a job file instead, so its arguments do not name the meeting.
    transcribe_parser.add_argument("--job", type=Path, help=argparse.SUPPRESS)
    transcribe_parser.add_argument(
        "--language", type=language_code_argument, help="spoken language (default: from the config)"
    )
    transcribe_parser.add_argument("--output", type=Path, help="transcript path (default: next to the recording)")
    transcribe_parser.add_argument("--wait-for-call-end", action="store_true", help=argparse.SUPPRESS)
    transcribe_parser.add_argument("--notify", action="store_true", help="show a notification when done")
    subcommands.add_parser("doctor", help="check that everything duotape needs is in place (changes nothing)")
    subcommands.add_parser("setup-obs", help="create the OBS Meeting profile and install the control script")
    subcommands.add_parser("tray", help=TRAY_HELP)
    _add_desktop_commands(subcommands)
    subcommands.add_parser("_tray")
    session_parser = subcommands.add_parser("_session")
    session_parser.add_argument("--mode", choices=RECORDING_MODES, required=True)
    session_parser.add_argument("--language", type=language_code_argument, required=True)
    session_parser.add_argument("--no-transcribe", action="store_true")
    subcommands.add_parser("_after-session")
    listening_copy_parser = subcommands.add_parser("_listening-copy")
    listening_copy_parser.add_argument("--job", type=Path, required=True)
    subcommands.add_parser("_catch-up")
    return parser


def _add_desktop_commands(subcommands: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add the commands that set up the desktop: they run without a login session (see ``SETUP_COMMAND_HANDLERS``)."""
    subcommands.add_parser(
        "install-desktop", help="add the launcher entry, the icons and (if there is none) a config for this user"
    )
    uninstall_parser = subcommands.add_parser(
        "uninstall-desktop", help=UNINSTALL_DESKTOP_HELP, description=UNINSTALL_DESKTOP_HELP
    )
    uninstall_parser.add_argument("--purge-config", action="store_true", help="also remove the config")
    uninstall_parser.add_argument(
        "--remove-obs-profile", action="store_true", help="also remove OBS's profile and collection from setup-obs"
    )
    shortcut_parser = subcommands.add_parser("gnome-shortcut", help="add, check or remove the GNOME keyboard shortcut")
    shortcut_parser.add_argument("action", choices=GNOME_SHORTCUT_ACTIONS)
    shortcut_parser.add_argument("--binding", help="the key, e.g. '<Super><Alt>r' (the default)")


def _add_recording_options(parser: argparse.ArgumentParser) -> None:
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--audio-only", dest="mode", action="store_const", const=AUDIO_MODE, help="no screen video")
    mode_group.add_argument("--video", dest="mode", action="store_const", const=VIDEO_MODE, help="screen video too")
    parser.add_argument(
        "--language",
        type=language_code_argument,
        help="spoken language for the transcript, e.g. en or de (default: from the config)",
    )
    parser.add_argument("--title", help="short title used in the folder name")
    parser.add_argument("--no-transcribe", action="store_true", help="skip the transcript this time")
