"""The transcript's text: whisper.cpp's segments read, cleaned of loops and echoes, joined into turns, as Markdown."""

from __future__ import annotations

import difflib
import json
import re
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from duotape.config import SECONDS_PER_MINUTE

# Consecutive segments by the same speaker closer than this are joined into one paragraph.
SAME_TURN_MAX_GAP_S = 2.0
# Segments made only of these characters carry no speech (whisper emits "-" for audio it cannot read).
NON_SPEECH_CHARACTERS = set("-–—.… ")
# A phrase of up to this many words repeated this many times in a row is a decoding loop, not speech.
LOOP_PHRASE_MAX_WORDS = 4
LOOP_MIN_REPEATS = 4
LOOP_PATTERN = re.compile(
    rf"(?P<phrase>\S+(?:\s+\S+){{0,{LOOP_PHRASE_MAX_WORDS - 1}}}?)(?:[\s,]+(?P=phrase)){{{LOOP_MIN_REPEATS - 1},}}"
)
# A "Me" segment that overlaps a "Them" segment and says much the same is the far side heard through the speakers.
BLEED_SIMILARITY_MIN = 0.6
BLEED_MARKER = "*(echo?)* "
WORD_PATTERN = re.compile(r"\w+")
SECONDS_PER_HOUR = 3600
TRANSCRIPT_SUFFIX = "_transcript.md"


class TranscriptionError(RuntimeError):
    """Raised when the recording cannot be read or a transcription step fails."""


@dataclass(frozen=True)
class Segment:
    """A stretch of speech by one speaker, timed from the start of the recording."""

    start_s: float
    end_s: float
    speaker: str
    text: str


def collapse_repetition_loops(text: str) -> str:
    """Replace a phrase repeated many times in a row with one copy marked with its count, e.g. "testing [×27]"."""

    def mark_loop(match: re.Match[str]) -> str:
        phrase = match.group("phrase")
        repeat_count = len(re.findall(re.escape(phrase), match.group(0)))
        return f"{phrase} [×{repeat_count}]"

    return LOOP_PATTERN.sub(mark_loop, text)


def _words(text: str) -> list[str]:
    return WORD_PATTERN.findall(text.casefold())


def _overlaps(first: Segment, second: Segment) -> bool:
    return min(first.end_s, second.end_s) - max(first.start_s, second.start_s) > 0


def mark_speaker_bleed(segments: Sequence[Segment], my_label: str, their_label: str) -> list[Segment]:
    """Mark "Me" segments that repeat an overlapping "Them" segment (the far side heard through speakers).

    Marked segments keep their text, prefixed with ``*(echo?)*``; nothing is removed, because a short real reply
    ("yes", "okay") can look like an echo.

    Parameters
    ----------
    segments
        Both speakers' segments.
    my_label, their_label
        The labels of the microphone side and the far side.

    Returns
    -------
    list[Segment]
        The same segments, in the same order, with echoes marked.
    """
    their_segments = [segment for segment in segments if segment.speaker == their_label]
    marked_segments: list[Segment] = []
    for segment in segments:
        is_echo = segment.speaker == my_label and any(
            _overlaps(segment, their_segment)
            and difflib.SequenceMatcher(None, _words(segment.text), _words(their_segment.text)).ratio()
            >= BLEED_SIMILARITY_MIN
            for their_segment in their_segments
        )
        marked_segments.append(replace(segment, text=f"{BLEED_MARKER}{segment.text}") if is_echo else segment)
    return marked_segments


def read_whisper_segments(json_path: Path, speaker: str) -> list[Segment]:
    """Turn whisper.cpp's JSON output into timed segments for one speaker.

    Raises
    ------
    TranscriptionError
        If the output cannot be read or does not have the expected shape.
    """
    try:
        # whisper.cpp can cut a multi-byte character in half; one bad byte must not cost the whole transcript.
        with json_path.open(encoding="utf-8", errors="replace") as json_file:
            whisper_output = json.load(json_file)
        segments: list[Segment] = []
        for item in whisper_output.get("transcription", []):
            text = collapse_repetition_loops(item.get("text", "").strip())
            is_empty = not text or set(text) <= NON_SPEECH_CHARACTERS
            is_repeat = bool(segments) and segments[-1].text == text
            if is_empty or is_repeat:  # drop filler and back-to-back duplicates (a residual hallucination pattern)
                continue
            offsets = item["offsets"]
            segments.append(Segment(offsets["from"] / 1000, offsets["to"] / 1000, speaker, text))
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as err:
        error_description = f"{type(err).__name__}: {err}"
        raise TranscriptionError(f"whisper.cpp's output for {speaker} could not be read ({error_description})") from err
    return segments


def join_turns(segments: Sequence[Segment]) -> list[Segment]:
    """Interleave both speakers by time and join each run of one speaker's segments into a turn."""
    turns: list[Segment] = []
    for segment in sorted(segments, key=lambda s: s.start_s):
        previous = turns[-1] if turns else None
        is_same_turn = (
            previous is not None
            and previous.speaker == segment.speaker
            and segment.start_s - previous.end_s <= SAME_TURN_MAX_GAP_S
        )
        if previous is not None and is_same_turn:
            joined_text = f"{previous.text} {segment.text}"
            turns[-1] = Segment(previous.start_s, max(previous.end_s, segment.end_s), previous.speaker, joined_text)
        else:
            turns.append(segment)
    return turns


def format_timestamp(seconds: float) -> str:
    """Format seconds as mm:ss, or h:mm:ss past the hour."""
    hours, remainder = divmod(int(seconds), SECONDS_PER_HOUR)
    minutes, secs = divmod(remainder, SECONDS_PER_MINUTE)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes:02d}:{secs:02d}"


def render_transcript(
    recording: Path, language: str, model_name: str, turns: Sequence[Segment], my_label: str, their_label: str
) -> str:
    """Build the Markdown transcript: a short header, then one ``[mm:ss] **Speaker:** text`` paragraph per turn."""
    generated_at = time.strftime("%Y-%m-%d %H:%M")
    header_lines = [
        f"# Transcript: {recording.stem}",
        "",
        f"Source: `{recording}`  ",
        f"Language: {language} · model: {model_name} · generated locally on {generated_at}  ",
        f"Speakers come from separate audio tracks: **{my_label}** is the microphone, "
        f"**{their_label}** is the other side. `*(echo?)*` marks a line of yours that repeats theirs "
        "(speakers heard by the microphone); `[×N]` marks a spot where the model looped.",
    ]
    turn_lines = [f"[{format_timestamp(turn.start_s)}] **{turn.speaker}:** {turn.text}" for turn in turns]
    return "\n".join(header_lines) + "\n\n" + "\n\n".join(turn_lines) + "\n"
