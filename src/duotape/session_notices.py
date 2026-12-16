"""The texts of the session's own notices: "Recording", the call-end guard's prompts, and how the session ended.

Each builder takes plain values and returns what a notice says; the supervisor decides when to show it, with which
key, urgency, icon and callback, and shows what the builder returns. Nothing here shows, logs or keeps state.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from duotape.audio_devices import ResolvedDevices
from duotape.call_guard import SoftCapAutoStop, describe_unanswered_soft_cap
from duotape.discard import KEEP_RECORDING_LABEL
from duotape.session_state import describe_recording

# "Recording" body lines.
# The speaker is not headphones or a headset, so the microphone also picks up the far side.
SPEAKERS_IN_USE_NOTE = "Speakers in use: your track will also pick up the other side."
# The recordings folder is on a filesystem without Unix permissions, such as a FAT or exFAT drive.
FOLDER_NOT_PRIVATE_NOTE = (
    "The meeting folder could not be made private: other users of this computer may read it. Its drive has no Unix "
    "permissions (FAT, exFAT, a network share?)."
)
# Without a tray icon, the notification is the session's visible sign, and says how to stop.
HOW_TO_STOP_NOTE = "Stop with the button here, your duotape key, or 'duotape stop'."

# The call-end guard's prompts, which share their buttons; the keep button's label is the discard question's.
CALL_ENDED_PROMPT_SUMMARY = "The call seems over — still recording"
SOFT_CAP_PROMPT_SUMMARY = "Still recording after a long time"
STOP_NOW_LABEL = "Stop now"
# Shown under the prompt's key when nobody answered it in time, as the session stops.
AUTO_STOP_SUMMARY = "Stopping the recording"
AUTO_STOP_BODY = "Nobody answered."

# How the session ended.
RECORDING_FAILED_SUMMARY = "Recording failed: no audio was saved"
# A problem of a video session whose separate-track audio file was not saved.
SEPARATE_TRACK_AUDIO_NOT_SAVED_PROBLEM = "The separate-track audio was not saved; the video has its own audio tracks."


@dataclass(frozen=True)
class NoticeText:
    """What a notice says.

    Parameters
    ----------
    summary
        The notice's title line.
    body
        Its body, lines joined with newlines.
    """

    summary: str
    body: str


@dataclass(frozen=True)
class GuardPromptText:
    """What one of the call-end guard's prompts says, and its buttons.

    Parameters
    ----------
    summary
        The prompt's title line.
    body
        What happens if nobody answers.
    buttons
        The buttons as ``(action id, label)`` pairs: stop first, then keep recording.
    """

    summary: str
    body: str
    buttons: tuple[tuple[str, str], ...]


def describe_recording_notice(
    mode: str,
    devices: ResolvedDevices,
    *,
    far_side_warning: str,
    is_folder_private: bool,
    video_note: str,
    is_tray_shown: bool,
) -> NoticeText:
    """Return the "Recording" notice: the mode, the devices, and what the user should know about them.

    The body names the microphone and the speaker, then adds a line for speakers that are not personal, for an old
    WirePlumber whose headset switch can lose the other side, for a meeting folder that cannot be made private, for a
    video that is unavailable, and, without a tray icon, for how to stop, in that order.

    Parameters
    ----------
    mode
        The mode being recorded, ``"audio"`` or ``"video"``.
    devices
        The microphone and the speaker being recorded.
    far_side_warning
        The warning about the headset switch, without its final period, or an empty string.
    is_folder_private
        Whether the meeting folder could be made owner-only.
    video_note
        Why video is unavailable, or an empty string.
    is_tray_shown
        Whether the tray icon is shown.

    Returns
    -------
    NoticeText
        The summary, such as "Recording · audio only", and the body.
    """
    microphone, speaker = devices.microphone, devices.speaker
    body_lines = [
        f"Mic: {microphone.description or microphone.name}",
        f"Speaker: {speaker.description or speaker.name}",
    ]
    if not devices.speaker_is_personal:
        body_lines.append(SPEAKERS_IN_USE_NOTE)
    if far_side_warning:
        body_lines.append(f"{far_side_warning}.")
    if not is_folder_private:
        body_lines.append(FOLDER_NOT_PRIVATE_NOTE)
    if video_note:
        body_lines.append(f"Video unavailable: {video_note}.")
    if not is_tray_shown:
        body_lines.append(HOW_TO_STOP_NOTE)
    return NoticeText(describe_recording(None, mode), "\n".join(body_lines))


def describe_call_ended_prompt(auto_stop_minutes: int, *, stop_action: str, keep_action: str) -> GuardPromptText:
    """Return the prompt shown when the call seems to have ended while the recording goes on.

    Parameters
    ----------
    auto_stop_minutes
        How many minutes the recording waits for an answer before it stops by itself.
    stop_action
        The action id of the "Stop now" button.
    keep_action
        The action id of the "Keep recording" button.

    Returns
    -------
    GuardPromptText
        The summary, the promise of a stop, and the two buttons.
    """
    stops_by_itself = f"It stops by itself in {auto_stop_minutes} min unless you keep it going."
    return GuardPromptText(CALL_ENDED_PROMPT_SUMMARY, stops_by_itself, _prompt_buttons(stop_action, keep_action))


def describe_soft_cap_prompt(
    soft_cap_auto_stop: SoftCapAutoStop,
    auto_stop_minutes: int,
    soft_cap_minutes: int,
    *,
    stop_action: str,
    keep_action: str,
) -> GuardPromptText:
    """Return the prompt shown when a recording has run as long as the soft cap.

    Parameters
    ----------
    soft_cap_auto_stop
        What an unanswered prompt does, which its body promises.
    auto_stop_minutes
        How many minutes the recording waits for an answer before it stops by itself.
    soft_cap_minutes
        The soft cap in minutes: during a call, the longest the recording waits for the call to end.
    stop_action
        The action id of the "Stop now" button.
    keep_action
        The action id of the "Keep recording" button.

    Returns
    -------
    GuardPromptText
        The summary, what happens unanswered, and the two buttons.
    """
    unanswered_promise = describe_unanswered_soft_cap(soft_cap_auto_stop, auto_stop_minutes, soft_cap_minutes)
    return GuardPromptText(SOFT_CAP_PROMPT_SUMMARY, unanswered_promise, _prompt_buttons(stop_action, keep_action))


def _prompt_buttons(stop_action: str, keep_action: str) -> tuple[tuple[str, str], ...]:
    """Return the guard prompts' buttons as ``(action id, label)`` pairs: "Stop now", then "Keep recording"."""
    return ((stop_action, STOP_NOW_LABEL), (keep_action, KEEP_RECORDING_LABEL))


def describe_end_state(
    *,
    has_recording: bool,
    duration: str,
    problems: Sequence[str],
    transcript_note: str,
    folder: Path | None,
) -> NoticeText:
    """Return the last notice of a session that was not discarded: saved, saved with problems, or failed.

    The body lists the problems, then the transcript note when there is one, then the meeting folder. The note is not
    a problem, so it does not change the summary.

    Parameters
    ----------
    has_recording
        Whether any audio or video was saved.
    duration
        The length recorded, formatted as a timestamp.
    problems
        What went wrong, one line each, in the order they happened.
    transcript_note
        That a transcript follows, or why none will, or an empty string.
    folder
        The meeting folder.

    Returns
    -------
    NoticeText
        The summary and the body.
    """
    if not has_recording:
        summary = RECORDING_FAILED_SUMMARY
    elif problems:
        summary = f"Saved {duration}, with problems"
    else:
        summary = f"Saved {duration}"
    body_lines = list(problems)
    if transcript_note:
        body_lines.append(transcript_note)
    body_lines.append(str(folder))
    return NoticeText(summary, "\n".join(body_lines))
