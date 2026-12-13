"""Local transcription with whisper.cpp, each speaker taken from their own audio track.

It accepts three layouts:

- duotape's ``.mka``: two mono streams, titled ``Them`` (the far side) and ``Me`` (the microphone);
- an OBS recording: track 2 = microphone, track 3 = far side;
- a stereo file from another recorder: left = far side, right = microphone.

Each side is extracted with gaps filled by silence (so a dropout never shifts later timestamps), transcribed
separately on the GPU, and merged by time. Nothing is uploaded.
"""

from __future__ import annotations

import difflib
import json
import logging
import os
import re
import shutil
import subprocess
import time
import wave
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from duotape.config import Settings, TranscriberSettings
from duotape.fs_utils import atomic_write_text
from duotape.media_descriptors import descriptor_input_arguments, descriptor_url_arguments, open_for_reading
from duotape.recording_folder import LISTENING_COPY_SUFFIX, is_listening_copy
from duotape.time_limited_process import run_with_time_limit
from duotape.transcription_work_folder import hold_work_folder
from duotape.whisper_time_limit import describe_duration, read_audio_duration_s, whisper_time_limit_s

LOGGER = logging.getLogger(__name__)

WHISPER_SAMPLE_RATE_HZ = 16000
WHISPER_BEAM_SIZE = 5
VAD_THRESHOLD = 0.5
VAD_MIN_SILENCE_MS = 500
# 0 = decode each window without conditioning on the previous text, which stops whisper's runaway repetition loops
# on noise, cross-talk or a language the model is weak at (measured on a test call, 2026-11-23).
WHISPER_MAX_CONTEXT_TOKENS = 0
WHISPER_ERROR_TAIL_CHARS = 800
WHISPER_HELP_TIMEOUT_S = 10
# A whisper-cli that does not know an option prints this line, then its usage, and exits 0.
WHISPER_UNKNOWN_ARGUMENT_PATTERN = re.compile(r"^error: unknown argument: .*$", re.MULTILINE)
WHISPER_VAD_OPTION = "--vad"
# The first release with voice activity detection (--vad), from 2025-06.
MINIMUM_WHISPER_CPP_VERSION = "1.7.6"
WHISPER_UPDATE_ADVICE = f"update whisper.cpp to {MINIMUM_WHISPER_CPP_VERSION} or later, for voice activity detection"
# The "Transcription failed" notification's body when a run reaches its time limit (whisper_time_limit.py).
WHISPER_STOPPED_MESSAGE_FORMAT = (
    "whisper.cpp was still working after {time_limit} on {audio_length} of audio, so it was stopped. "
    "To try again without a time limit, run duotape transcribe on the recording."
)
# One journal line per run, so the time limit's factor can be checked against real runs. It gives times only: a log
# line never names the meeting, its folder or a path.
WHISPER_EXITED_LOG_FORMAT = "whisper.cpp exited with status %d after %.0f s on %.0f s of audio (time limit: %s)"
WHISPER_STOPPED_LOG_FORMAT = "whisper.cpp was stopped after %.0f s on %.0f s of audio, at its time limit of %.0f s"
NO_TIME_LIMIT_LOG_TEXT = "none"
# Fill timestamp gaps with silence and start at 0, so both tracks share one timeline even after a dropout.
GAP_PRESERVING_RESAMPLE = "aresample=async=1:first_pts=0"
STEREO_FAR_SIDE_FILTER = "pan=mono|c0=c0"
STEREO_MICROPHONE_FILTER = "pan=mono|c0=c1"
DUOTAPE_STREAM_COUNT = 2
OBS_MIN_AUDIO_STREAMS = 3
OBS_MICROPHONE_STREAM = "0:a:1"
OBS_FAR_SIDE_STREAM = "0:a:2"
STEREO_CHANNELS = 2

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
SECONDS_PER_MINUTE = 60
SECONDS_PER_HOUR = 3600
TRANSCRIPT_SUFFIX = "_transcript.md"


class TranscriptionError(RuntimeError):
    """Raised when the recording cannot be read or a transcription step fails."""


@dataclass(frozen=True)
class StreamInfo:
    """One audio stream of a recording: its channel count and title tag."""

    channels: int
    title: str


@dataclass(frozen=True)
class SpeakerTrack:
    """One speaker's audio inside the recording: the label and the ffmpeg arguments that select it."""

    label: str
    ffmpeg_arguments: tuple[str, ...]


@dataclass(frozen=True)
class Segment:
    """A stretch of speech by one speaker, timed from the start of the recording."""

    start_s: float
    end_s: float
    speaker: str
    text: str


def _select(stream: str, audio_filter: str | None = None) -> tuple[str, ...]:
    filter_chain = f"{audio_filter},{GAP_PRESERVING_RESAMPLE}" if audio_filter else GAP_PRESERVING_RESAMPLE
    return ("-map", stream, "-af", filter_chain)


def choose_speaker_tracks(stream_layout: Sequence[StreamInfo], my_label: str, their_label: str) -> list[SpeakerTrack]:
    """Work out where each speaker's audio is, from the recording's audio streams.

    Parameters
    ----------
    stream_layout
        The recording's audio streams, in order.
    my_label, their_label
        The labels for the microphone side and the far side.

    Returns
    -------
    list[SpeakerTrack]
        The microphone track first, then the far side.

    Raises
    ------
    TranscriptionError
        If the layout is none of the three supported ones.
    """
    stream_count = len(stream_layout)
    if stream_count >= OBS_MIN_AUDIO_STREAMS:
        return [
            SpeakerTrack(my_label, _select(OBS_MICROPHONE_STREAM)),
            SpeakerTrack(their_label, _select(OBS_FAR_SIDE_STREAM)),
        ]
    if stream_count == DUOTAPE_STREAM_COUNT:
        titles = [stream.title.casefold() for stream in stream_layout]
        my_index = titles.index("me") if "me" in titles else 1
        their_index = 1 - my_index
        return [
            SpeakerTrack(my_label, _select(f"0:a:{my_index}")),
            SpeakerTrack(their_label, _select(f"0:a:{their_index}")),
        ]
    if stream_count == 1 and stream_layout[0].channels == STEREO_CHANNELS:
        return [
            SpeakerTrack(my_label, _select("0:a:0", STEREO_MICROPHONE_FILTER)),
            SpeakerTrack(their_label, _select("0:a:0", STEREO_FAR_SIDE_FILTER)),
        ]
    channel_counts = [stream.channels for stream in stream_layout]
    raise TranscriptionError(
        f"the recording has {stream_count} audio stream(s) with channels {channel_counts}; expected duotape's "
        "2 mono streams, an OBS file with 3 tracks, or a stereo file (left = the other side, right = you)"
    )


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


def default_transcript_path(recording: Path) -> Path:
    """Return ``<recording stem>_transcript.md`` next to the recording."""
    return recording.with_name(f"{recording.stem}{TRANSCRIPT_SUFFIX}")


def missing_transcriber_files(transcriber: TranscriberSettings, language: str) -> list[Path]:
    """Return the files whisper.cpp needs for a language that do not exist.

    Parameters
    ----------
    transcriber
        Where whisper.cpp and its models are.
    language
        The spoken language code, which picks the whisper model.

    Returns
    -------
    list[Path]
        The missing ones of whisper-cli, the VAD model and the model for the language; empty when all exist.
    """
    required_files = [transcriber.whisper_cli, transcriber.vad_model, transcriber.model_for(language)]
    return [path for path in required_files if not path.exists()]


def check_prerequisites(transcriber: TranscriberSettings, language: str) -> Path:
    """Fail early, with a clear message, if a tool or model the run needs is missing.

    Parameters
    ----------
    transcriber
        Where whisper.cpp and its models are.
    language
        The spoken language code, which picks the whisper model.

    Returns
    -------
    Path
        The whisper model for the language.

    Raises
    ------
    TranscriptionError
        If whisper-cli, the VAD model or the language's model is missing, or ffmpeg or ffprobe is not installed.
    """
    model_path = transcriber.model_for(language)
    missing_files = [str(path) for path in missing_transcriber_files(transcriber, language)]
    if missing_files:
        raise TranscriptionError(f"missing transcriber files: {', '.join(missing_files)}")
    for tool in ("ffmpeg", "ffprobe"):
        if shutil.which(tool) is None:
            raise TranscriptionError(f"{tool} is not installed")
    return model_path


def read_stream_layout(recording: Path) -> list[StreamInfo]:
    """Return the channel count and title of every audio stream in the recording, in order.

    ffprobe reads the recording through an inherited descriptor, so its arguments do not name the meeting.
    """
    try:
        with open_for_reading(recording) as recording_descriptor:
            probe_command = [
                "ffprobe", "-v", "error", "-select_streams", "a",
                "-show_entries", "stream=channels:stream_tags=title", "-of", "json",
                *descriptor_url_arguments(recording_descriptor),
            ]  # fmt: skip
            probe = subprocess.run(
                probe_command, capture_output=True, text=True, check=True, pass_fds=(recording_descriptor,)
            )
    except subprocess.CalledProcessError as err:
        raise TranscriptionError(f"ffprobe could not read {recording}: {err.stderr.strip()}") from err
    except OSError as err:
        raise TranscriptionError(f"ffprobe could not be run on the recording: {err}") from err
    try:
        streams = json.loads(probe.stdout).get("streams", [])
        return [
            StreamInfo(int(stream.get("channels", 0)), stream.get("tags", {}).get("title", "")) for stream in streams
        ]
    except (ValueError, TypeError, AttributeError) as err:
        raise TranscriptionError(f"ffprobe's description of {recording} could not be read: {err}") from err


def extract_speaker_audio(recording: Path, track: SpeakerTrack, wav_path: Path) -> None:
    """Write one speaker's audio as the 16 kHz mono WAV that whisper.cpp reads.

    ffmpeg reads the recording through an inherited descriptor, and writes the WAV by its name in its own folder, so
    its arguments do not name the meeting.
    """
    try:
        with open_for_reading(recording) as recording_descriptor:
            extract_command = [
                "ffmpeg", "-v", "error", "-y", *descriptor_input_arguments(recording_descriptor),
                *track.ffmpeg_arguments,
                "-ac", "1", "-ar", str(WHISPER_SAMPLE_RATE_HZ), wav_path.name,
            ]  # fmt: skip
            subprocess.run(
                extract_command,
                capture_output=True,
                text=True,
                check=True,
                cwd=wav_path.parent,
                pass_fds=(recording_descriptor,),
            )
    except subprocess.CalledProcessError as err:
        raise TranscriptionError(f"could not extract {track.label}'s audio: {err.stderr.strip()}") from err
    except OSError as err:
        raise TranscriptionError(f"ffmpeg could not be run on the recording: {err}") from err


def _whisper_environment(transcriber: TranscriberSettings) -> dict[str, str]:
    """Return the environment whisper-cli runs in: duotape's, with whisper.cpp's own libraries found first."""
    return dict(os.environ, LD_LIBRARY_PATH=str(transcriber.library_dir))


def whisper_supports_vad(transcriber: TranscriberSettings) -> bool | None:
    """Return whether whisper-cli lists the ``--vad`` option in its help.

    Returns
    -------
    bool | None
        None when whisper-cli cannot be run, or fails without listing the option.
    """
    help_command = [str(transcriber.whisper_cli), "--help"]
    try:
        completed = subprocess.run(
            help_command, env=_whisper_environment(transcriber), capture_output=True, text=True, errors="replace",
            timeout=WHISPER_HELP_TIMEOUT_S,
        )  # fmt: skip
    except (OSError, subprocess.TimeoutExpired):
        return None
    # whisper-cli prints its help on stderr.
    if WHISPER_VAD_OPTION in completed.stdout + completed.stderr:
        return True
    return False if completed.returncode == 0 else None


def run_whisper(
    transcriber: TranscriberSettings,
    model_path: Path,
    wav_path: Path,
    language: str,
    output_base: Path,
    *,
    audio_duration_s: float,
    time_limit_s: float | None = None,
) -> Path:
    """Transcribe one WAV with whisper.cpp and return the path of its JSON output.

    whisper-cli runs in the WAV's folder, which must also hold ``output_base``, and is given both by name only, so its
    arguments do not name the meeting. Each run logs one line with how long it took on how much audio.

    Parameters
    ----------
    transcriber
        whisper.cpp's program, libraries and VAD model, and its thread count.
    model_path
        The model to transcribe with.
    wav_path
        The 16 kHz mono WAV to transcribe.
    language
        The spoken language.
    output_base
        The JSON output's path without its suffix, in the WAV's folder.
    audio_duration_s
        The WAV's length in seconds, for the log line and the message of a run stopped at its time limit.
    time_limit_s
        How long whisper.cpp may run, in seconds, before it is ended (``time_limited_process.py``); None for no limit.

    Returns
    -------
    Path
        whisper.cpp's JSON output.

    Raises
    ------
    TranscriptionError
        If whisper.cpp cannot be run, fails, writes no output, or is still working at its time limit.
    """
    whisper_command = [
        str(transcriber.whisper_cli), "-m", str(model_path), "-f", wav_path.name, "-l", language,
        "-bs", str(WHISPER_BEAM_SIZE), "-t", str(transcriber.threads), "-mc", str(WHISPER_MAX_CONTEXT_TOKENS),
        "-oj", "-of", output_base.name, "-np",
        "--vad", "-vm", str(transcriber.vad_model), "-vt", str(VAD_THRESHOLD), "-vsd", str(VAD_MIN_SILENCE_MS),
    ]  # fmt: skip
    started_s = time.monotonic()
    try:
        completed = run_with_time_limit(
            whisper_command, time_limit_s=time_limit_s, cwd=wav_path.parent, env=_whisper_environment(transcriber)
        )
    except OSError as err:
        raise TranscriptionError(f"whisper.cpp could not be run ({transcriber.whisper_cli}): {err}") from err
    except subprocess.TimeoutExpired as err:
        # Only a run with a limit can reach it, and it has been ended and reaped by now. The limit reported is the
        # caller's: an older Python's TimeoutExpired can give the time that was left instead.
        reached_time_limit_s = err.timeout if time_limit_s is None else time_limit_s
        LOGGER.info(WHISPER_STOPPED_LOG_FORMAT, time.monotonic() - started_s, audio_duration_s, reached_time_limit_s)
        stopped_message = WHISPER_STOPPED_MESSAGE_FORMAT.format(
            time_limit=describe_duration(reached_time_limit_s), audio_length=describe_duration(audio_duration_s)
        )
        raise TranscriptionError(stopped_message) from err
    time_limit_text = NO_TIME_LIMIT_LOG_TEXT if time_limit_s is None else f"{time_limit_s:.0f} s"
    elapsed_s = time.monotonic() - started_s
    LOGGER.info(WHISPER_EXITED_LOG_FORMAT, completed.returncode, elapsed_s, audio_duration_s, time_limit_text)
    json_path = output_base.with_suffix(".json")
    if completed.returncode != 0 or not json_path.exists():
        # The line naming the unknown option comes before the whole usage text, which the tail below would keep.
        unknown_argument = WHISPER_UNKNOWN_ARGUMENT_PATTERN.search(completed.stderr)
        if unknown_argument is not None:
            raise TranscriptionError(f"whisper.cpp is too old ('{unknown_argument.group(0)}'): {WHISPER_UPDATE_ADVICE}")
        stderr_tail = completed.stderr[-WHISPER_ERROR_TAIL_CHARS:].strip()
        raise TranscriptionError(f"whisper.cpp failed (exit {completed.returncode}): {stderr_tail}")
    return json_path


def _read_speaker_audio_duration_s(wav_path: Path, track: SpeakerTrack) -> float:
    """Return the length of one speaker's extracted audio, in seconds.

    Raises
    ------
    TranscriptionError
        If the WAV's header cannot be read. Its message gives the reason only: an OSError's own text names the WAV,
        in the meeting folder, and the message goes to stderr, which is the journal for the unit.
    """
    unreadable_message_start = f"the length of {track.label}'s audio could not be read"
    try:
        return read_audio_duration_s(wav_path)
    except (wave.Error, EOFError) as err:
        # Their texts name no file.
        raise TranscriptionError(f"{unreadable_message_start}: {err}") from err
    except OSError as err:
        reason = err.strerror or type(err).__name__
        raise TranscriptionError(f"{unreadable_message_start}: {reason}") from err


def _ignore_progress(_message: str) -> None:
    """Drop a progress message; the default for callers that show none."""


def transcribe_recording(
    recording: Path,
    language: str,
    settings: Settings,
    output_path: Path | None = None,
    *,
    report_progress: Callable[[str], None] = _ignore_progress,
    limit_whisper_time: bool = False,
) -> Path:
    """Transcribe both speakers of a recording into one private Markdown file.

    Parameters
    ----------
    recording
        A duotape ``.mka``, an OBS recording, or a stereo file (left = far side, right = microphone).
    language
        The spoken language; it uses its own model from the settings, or the default model.
    settings
        Transcriber paths and speaker labels.
    output_path
        Where to write; ``default_transcript_path(recording)`` when omitted.
    report_progress
        Called with a short message before each track is transcribed and before the transcript is written.
    limit_whisper_time
        Whether each whisper.cpp run is ended once it has taken four times the length of its audio, and at least 30
        minutes (``whisper_time_limit.py``). The automatic transcription sets it: transcripts are made one at a time,
        so a hung run would hold up every later one. Without it, a run has no limit.

    Returns
    -------
    Path
        The transcript's path.

    Raises
    ------
    TranscriptionError
        If the file is duotape's listening copy (its ``.mka`` is beside it), a tool or model is missing, the layout
        is unsupported, a step fails, or whisper.cpp is still working at its time limit. The work folder is removed
        all the same, and a whisper.cpp stopped at its limit is reaped before it is.
    """
    if is_listening_copy(recording):
        lossless_recording = recording.with_name(f"{recording.name.removesuffix(LISTENING_COPY_SUFFIX)}.mka")
        # Without its .mka beside it, the file is another tool's, and the layout check decides what it holds.
        if lossless_recording.exists():
            raise TranscriptionError(
                f"{recording.name} is the listening copy, both sides mixed into one track; "
                f"transcribe {lossless_recording.name} instead"
            )
    model_path = check_prerequisites(settings.transcriber, language)
    speaker_tracks = choose_speaker_tracks(read_stream_layout(recording), settings.my_label, settings.their_label)
    all_segments: list[Segment] = []
    # Intermediate audio is private too: its work folder is removed when the run ends, whether it succeeds or not,
    # and a killed run's by the next transcription in this meeting folder or by the next catch-up.
    with hold_work_folder(recording.parent) as work_dir:
        track_count = len(speaker_tracks)
        for track_number, track in enumerate(speaker_tracks):
            track_position = track_number + 1
            report_progress(f"transcribing {track.label} ({track_position} of {track_count})…")
            wav_path = work_dir / f"track{track_number}.wav"
            extract_speaker_audio(recording, track, wav_path)
            audio_duration_s = _read_speaker_audio_duration_s(wav_path, track)
            time_limit_s = whisper_time_limit_s(audio_duration_s) if limit_whisper_time else None
            json_path = run_whisper(
                settings.transcriber, model_path, wav_path, language, work_dir / f"track{track_number}",
                audio_duration_s=audio_duration_s, time_limit_s=time_limit_s,
            )  # fmt: skip
            all_segments.extend(read_whisper_segments(json_path, track.label))
    report_progress("writing the transcript…")
    marked_segments = mark_speaker_bleed(all_segments, settings.my_label, settings.their_label)
    turns = join_turns(marked_segments)
    transcript_path = output_path or default_transcript_path(recording)
    transcript = render_transcript(recording, language, model_path.name, turns, settings.my_label, settings.their_label)
    atomic_write_text(transcript_path, transcript)
    return transcript_path
