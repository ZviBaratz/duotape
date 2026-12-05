"""The transcription turn: one transcript is made at a time, by the transcription unit that holds the turn.

Several whisper runs at once can run out of GPU or shared memory, and a transcription that fails is not tried again,
so its transcript would be lost. Two recordings that end close together each start a transcription unit: once its
call has ended, each takes the turn before it makes its transcript, and lets it go once the transcript is written or
its failure reported.

The turn is an exclusive ``flock`` on a file in the owner-only runtime folder. The kernel lets go of it when the
process that holds it ends, however it ends, so a killed unit never keeps the next one waiting.
"""

from __future__ import annotations

import fcntl
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager

from duotape.fs_utils import PRIVATE_FILE_MODE
from duotape.runtime_paths import RuntimePaths

__all__ = ["hold_transcription_turn"]

LOGGER = logging.getLogger(__name__)
# The lock file is opened for the lock alone, created owner-only. Never through a link, which could point anywhere;
# never inherited by the programs the transcription runs (ffmpeg, whisper-cli), so none of them keeps the turn.
TURN_LOCK_OPEN_FLAGS = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC
TURN_NOT_TAKEN_LOG_FORMAT = "cannot take the transcription turn; transcribing without it: %s"


@contextmanager
def hold_transcription_turn(paths: RuntimePaths) -> Iterator[None]:
    """Wait until no other transcription holds the turn, then hold it for the block.

    The wait has no time limit. A stop signal whose handler raises (the unit's ``SystemExit`` on SIGTERM) ends it:
    Python does not retry a system call that a signal interrupted when the handler raised (PEP 475).

    A turn that cannot be taken (the lock file cannot be opened or locked) is logged, and the block runs without it:
    the turn exists to keep transcripts, and must not cost one.

    Parameters
    ----------
    paths
        The runtime folder that holds the turn's lock file.
    """
    lock_descriptor = _take_turn(paths)
    try:
        yield
    finally:
        if lock_descriptor is not None:
            # The descriptor is the lock's only one, so closing it lets the turn go.
            os.close(lock_descriptor)


def _take_turn(paths: RuntimePaths) -> int | None:
    """Wait for the turn and return the descriptor that holds it, or None (logged) when it cannot be taken."""
    lock_file = paths.transcription_turn_lock_file
    try:
        lock_descriptor = os.open(lock_file, TURN_LOCK_OPEN_FLAGS, PRIVATE_FILE_MODE)
    except OSError as err:
        LOGGER.warning(TURN_NOT_TAKEN_LOG_FORMAT, err)
        return None
    try:
        fcntl.flock(lock_descriptor, fcntl.LOCK_EX)
    except OSError as err:
        os.close(lock_descriptor)
        LOGGER.warning(TURN_NOT_TAKEN_LOG_FORMAT, err)
        return None
    except BaseException:
        # A stop signal ended the wait: the turn was never held.
        os.close(lock_descriptor)
        raise
    return lock_descriptor
