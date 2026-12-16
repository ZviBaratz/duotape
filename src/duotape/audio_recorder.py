"""The audio recorder: the far side (the speaker's monitor) and the microphone as two independent FLAC streams.

One ffmpeg process reads both PipeWire nodes through the PulseAudio API. Each input has its own filter graph and its
own wall-clock timestamps, so a dropout leaves a gap instead of shifting the rest of the track. ffmpeg would start
each input at zero on its own, dropping the time between opening the two, so the microphone is synced to the far
side's clock (``-isync``): the two tracks stay in step, to within the devices' latency. The inputs are not
independent, though: ffmpeg 7 and later read them in step, so a device that stops delivering audio holds up the other
track too (``watchdog`` reports it). A side branch of each graph meters the input once a second into a levels file.
"""

from __future__ import annotations

import os
import signal
import subprocess
from dataclasses import dataclass
from pathlib import Path

from duotape.fs_utils import PRIVATE_FILE_MODE, set_mode_where_supported
from duotape.media_descriptors import create_for_writing, descriptor_url_arguments, open_for_reading

SAMPLE_RATE_HZ = 48000
METER_WINDOW_SAMPLES = SAMPLE_RATE_HZ  # one level per second
RMS_LEVEL_KEY = "lavfi.astats.Overall.RMS_level"
PULSE_CLIENT_NAME = "duotape"
# ffmpeg exits 0, or 255 when it finished the file after the SIGINT that stops it.
CLEAN_EXIT_CODES = (0, 255)
THEM_TRACK = "them"
ME_TRACK = "me"
# The order of ffmpeg's inputs: the far side first, as the clock the microphone is synced to.
THEM_INPUT_INDEX = 0
ME_INPUT_INDEX = 1
# How much of ffmpeg's log is quoted when it exits unexpectedly: its last lines say why.
LOG_TAIL_LINES = 5
# Characters with a meaning in a filter option value (level 1) and in a filtergraph description (level 2).
OPTION_VALUE_SPECIAL_CHARACTERS = "\\':"
FILTERGRAPH_SPECIAL_CHARACTERS = "\\'[],;"
FFMPEG_NOT_INSTALLED_PROBLEM = "ffmpeg is not installed"


class AudioRecorderError(RuntimeError):
    """Raised when the audio recorder cannot be started."""


@dataclass(frozen=True)
class AudioRecordingPlan:
    """What the audio recorder reads and writes.

    Attributes
    ----------
    output_file
        The ``.mka`` to write: stream 0 = Them (far side), stream 1 = Me (microphone).
    speaker_monitor
        The PulseAudio source name of the speaker's monitor, ``<sink node name>.monitor``.
    microphone
        The microphone's node name.
    their_levels_file, my_levels_file
        Where each track's per-second RMS level is printed.
    """

    output_file: Path
    speaker_monitor: str
    microphone: str
    their_levels_file: Path
    my_levels_file: Path


def _escape(value: str, special_characters: str) -> str:
    return "".join(f"\\{character}" if character in special_characters else character for character in value)


def escape_filter_value(value: str) -> str:
    """Escape a filter option value (such as a file path) for use inside a ``-filter_complex`` description."""
    option_level_escaped = _escape(value, OPTION_VALUE_SPECIAL_CHARACTERS)
    return _escape(option_level_escaped, FILTERGRAPH_SPECIAL_CHARACTERS)


def _track_filter_graph(input_index: int, output_label: str, levels_file: Path) -> str:
    """Pass one input through to ``[output_label]`` and meter it once a second into ``levels_file``."""
    meter_label = f"meter{input_index}"
    meter_chain = (
        f"[{meter_label}]asetnsamples=n={METER_WINDOW_SAMPLES},astats=metadata=1:reset=1,"
        f"ametadata=mode=print:key={RMS_LEVEL_KEY}:file={escape_filter_value(str(levels_file))}:direct=1,anullsink"
    )
    return f"[{input_index}:a]asplit=2[{output_label}][{meter_label}];{meter_chain}"


def _pulse_input(source_name: str, stream_name: str) -> list[str]:
    return [
        "-f", "pulse",
        "-name", PULSE_CLIENT_NAME,
        "-stream_name", stream_name,
        "-sample_rate", str(SAMPLE_RATE_HZ),
        "-channels", "1",
        "-i", source_name,
    ]  # fmt: skip


def build_ffmpeg_command(plan: AudioRecordingPlan, output_descriptor: int) -> list[str]:
    """Build the recorder's ffmpeg argv (never run through a shell, so node names pass through unchanged).

    ffmpeg writes ``plan.output_file`` through ``output_descriptor``, which it inherits: the file's path holds the
    meeting's title, and every local user can read a process's arguments.
    """
    return [
        "ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "warning",
        *_pulse_input(plan.speaker_monitor, THEM_TRACK),
        "-isync", str(THEM_INPUT_INDEX), *_pulse_input(plan.microphone, ME_TRACK),
        "-filter_complex", _track_filter_graph(THEM_INPUT_INDEX, THEM_TRACK, plan.their_levels_file),
        "-filter_complex", _track_filter_graph(ME_INPUT_INDEX, ME_TRACK, plan.my_levels_file),
        "-map", f"[{THEM_TRACK}]", "-map", f"[{ME_TRACK}]",
        "-c:a", "flac",
        "-metadata:s:a:0", "title=Them",
        "-metadata:s:a:1", "title=Me",
        "-f", MATROSKA_FORMAT, *descriptor_url_arguments(output_descriptor),
    ]  # fmt: skip


class AudioRecorder:
    """Runs and supervises the ffmpeg audio recorder.

    Parameters
    ----------
    plan
        What to record and where.
    log_file
        Where ffmpeg's warnings and errors go (owner-only).
    """

    def __init__(self, plan: AudioRecordingPlan, log_file: Path) -> None:
        self.plan = plan
        self._log_file = log_file
        self._process: subprocess.Popen[bytes] | None = None

    def start(self) -> None:
        """Start recording.

        Raises
        ------
        AudioRecorderError
            If ffmpeg is missing or cannot be started.
        """
        try:
            # Created owner-only, so the log is private even where chmod is refused (a FAT or exFAT drive).
            log_descriptor = os.open(self._log_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, PRIVATE_FILE_MODE)
            log_handle = os.fdopen(log_descriptor, "ab")
            with log_handle, create_for_writing(self.plan.output_file) as output_descriptor:
                set_mode_where_supported(self._log_file, PRIVATE_FILE_MODE)
                command = build_ffmpeg_command(self.plan, output_descriptor)
                self._process = subprocess.Popen(
                    command,
                    stdin=subprocess.DEVNULL,
                    stdout=log_handle,
                    stderr=log_handle,
                    pass_fds=(output_descriptor,),
                )
        except FileNotFoundError as err:
            raise AudioRecorderError(FFMPEG_NOT_INSTALLED_PROBLEM) from err
        except OSError as err:
            raise AudioRecorderError(f"could not start ffmpeg: {err}") from err

    @property
    def pid(self) -> int | None:
        """The ffmpeg process id, once started."""
        return self._process.pid if self._process else None

    def log_tail(self, max_lines: int = LOG_TAIL_LINES) -> str:
        """Return the last lines ffmpeg logged (an empty string when there is no log or it cannot be read)."""
        try:
            log_lines = self._log_file.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        return "\n".join(log_lines[-max_lines:])

    def is_alive(self) -> bool:
        """Return whether ffmpeg is still running."""
        return self._process is not None and self._process.poll() is None

    @property
    def returncode(self) -> int | None:
        """Ffmpeg's exit status, once it has exited."""
        return self._process.poll() if self._process else None

    def wait(self, timeout_s: float) -> int | None:
        """Wait for ffmpeg to exit; return its exit status, or None if it is still running after the timeout."""
        if self._process is None:
            return None
        try:
            return self._process.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            return None

    def interrupt(self) -> None:
        """Ask ffmpeg to finish the file and exit (SIGINT, as on Ctrl-C)."""
        if self.is_alive() and self._process is not None:
            self._process.send_signal(signal.SIGINT)

    def kill(self) -> None:
        """Stop ffmpeg at once; the file may lack its final index but stays readable."""
        if self.is_alive() and self._process is not None:
            self._process.kill()


FFPROBE_TIMEOUT_S = 30
MATROSKA_FORMAT = "matroska"


def count_audio_streams(recording: Path) -> int:
    """Return how many audio streams a recording has (0 when it is missing or unreadable)."""
    probe_command = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "a",
        "-show_entries",
        "stream=index",
        "-of",
        "csv=p=0",
    ]
    try:
        with open_for_reading(recording) as recording_descriptor:
            probe = subprocess.run(
                [*probe_command, *descriptor_url_arguments(recording_descriptor)],
                capture_output=True,
                text=True,
                check=True,
                timeout=FFPROBE_TIMEOUT_S,
                pass_fds=(recording_descriptor,),
            )
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        return 0
    return len([line for line in probe.stdout.splitlines() if line.strip()])
