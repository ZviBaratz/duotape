"""The forgotten-recording guard.

A headset microphone records the whole room for as long as a session runs, so duotape watches for the end of the
call. Once another application (the call) has captured from a microphone, the guard is armed; when that capture has
been gone for a grace period, it asks whether to stop, and stops by itself if nobody answers. A soft cap asks the
same question after a long recording, whether or not a call was ever seen; what an unanswered soft cap does is
configurable (``SoftCapAutoStop``). Waiting for the call to end has a ceiling of one more soft-cap period, since a
microphone capture that never ends (an always-on app, an OBS left open) would otherwise keep the room recorded.
"""

from __future__ import annotations

from enum import StrEnum


class GuardAction(StrEnum):
    """What the supervisor should do after an observation."""

    NONE = "none"
    PROMPT_CALL_ENDED = "prompt-call-ended"
    PROMPT_SOFT_CAP = "prompt-soft-cap"
    PROMPT_WITHDRAWN = "prompt-withdrawn"
    AUTO_STOP = "auto-stop"


MINUTES_PER_HOUR = 60
# The soft-cap question's promise when an unanswered one never stops the recording.
KEEPS_RECORDING_PROMISE = "It keeps recording until you stop it."


class SoftCapAutoStop(StrEnum):
    """What an unanswered soft-cap question does once its wait is over."""

    UNLESS_IN_CALL = "unless-in-call"  # stop once no other application holds a microphone, or a soft cap later
    ALWAYS = "always"  # stop, even during a call
    NEVER = "never"  # the question only informs; the call-end guard still stops a recording whose call ended


def describe_unanswered_soft_cap(
    soft_cap_auto_stop: SoftCapAutoStop, auto_stop_minutes: int, soft_cap_minutes: int
) -> str:
    """Return the soft-cap question's promise about what happens if nobody answers it."""
    stops_by_itself = f"It stops by itself in {auto_stop_minutes} min unless you keep it going."
    if soft_cap_auto_stop is SoftCapAutoStop.ALWAYS:
        return stops_by_itself
    if soft_cap_auto_stop is SoftCapAutoStop.UNLESS_IN_CALL:
        waits_for_the_call = (
            f"during a call, it waits for the call to end, at most {_format_minutes(soft_cap_minutes)} more"
        )
        return f"{stops_by_itself.removesuffix('.')}; {waits_for_the_call}."
    return KEEPS_RECORDING_PROMISE


def _format_minutes(minutes: int) -> str:
    """Return a duration in whole hours when it is one ("4 h"), otherwise in minutes ("90 min")."""
    if minutes % MINUTES_PER_HOUR == 0:
        return f"{minutes // MINUTES_PER_HOUR} h"
    return f"{minutes} min"


class CallEndGuard:
    """Decides when to ask "still recording?" and when to stop unanswered.

    Parameters
    ----------
    grace_s
        How long the call's microphone capture must have been gone before the guard asks.
    auto_stop_after_prompt_s
        How long an unanswered question waits before the guard says stop.
    soft_cap_s
        Recording time after which the guard asks whether to keep going.
    soft_cap_auto_stop
        What an unanswered soft-cap question does once ``auto_stop_after_prompt_s`` has passed.

    Notes
    -----
    All times are seconds since the session started.
    """

    def __init__(
        self,
        grace_s: float,
        auto_stop_after_prompt_s: float,
        soft_cap_s: float,
        *,
        soft_cap_auto_stop: SoftCapAutoStop = SoftCapAutoStop.UNLESS_IN_CALL,
    ) -> None:
        self._grace_s = grace_s
        self._soft_cap_auto_stop = soft_cap_auto_stop
        self._auto_stop_after_prompt_s = auto_stop_after_prompt_s
        self._soft_cap_s = soft_cap_s
        self._next_soft_cap_s = soft_cap_s
        self._is_armed = False
        self._released_since_s: float | None = None
        # While an unanswered soft-cap question waits for the call to end: since when no call has been seen.
        self._call_absent_since_s: float | None = None
        self._active_prompt: GuardAction | None = None
        self._prompted_at_s = 0.0

    def observe(self, now_s: float, others_capturing: bool | None) -> GuardAction:
        """Take one observation and return the action it calls for.

        Parameters
        ----------
        now_s
            Seconds since the session started.
        others_capturing
            Whether another application is capturing from a microphone right now, or None when that is unknown
            (the audio graph could not be read). An unknown state never counts as the end of the call; the soft cap
            and a question that is already on screen go on regardless, and an unanswered soft-cap question that
            waits for the call to end counts it as no call (for the same grace period).

        Returns
        -------
        GuardAction
            A prompt (returned once), its withdrawal when the call resumes, an auto-stop, or nothing.
        """
        if self._active_prompt is not None:
            call_resumed = self._active_prompt is GuardAction.PROMPT_CALL_ENDED and others_capturing
            if call_resumed:
                self._active_prompt = None
                self._released_since_s = None
                return GuardAction.PROMPT_WITHDRAWN
            self._track_the_call_during_the_soft_cap(now_s, others_capturing)
            is_wait_over = now_s - self._prompted_at_s >= self._auto_stop_after_prompt_s
            if is_wait_over and self._may_stop_unanswered(now_s):
                return GuardAction.AUTO_STOP
            return GuardAction.NONE
        if now_s >= self._next_soft_cap_s:
            if self._soft_cap_auto_stop is SoftCapAutoStop.NEVER:
                # The question only informs: it opens no prompt, so the call-end guard keeps watching, and it is
                # asked again after another soft-cap period.
                self._next_soft_cap_s = now_s + self._soft_cap_s
                return GuardAction.PROMPT_SOFT_CAP
            prompt = self._prompt(GuardAction.PROMPT_SOFT_CAP, now_s)
            # A recording with no call in it stops when the question's wait is over, as it always did.
            self._track_the_call_during_the_soft_cap(now_s, others_capturing)
            return prompt
        if others_capturing is None:
            return GuardAction.NONE
        if others_capturing:
            self._is_armed = True
            self._released_since_s = None
            return GuardAction.NONE
        if not self._is_armed:
            return GuardAction.NONE
        if self._released_since_s is None:
            self._released_since_s = now_s
        if now_s - self._released_since_s >= self._grace_s:
            return self._prompt(GuardAction.PROMPT_CALL_ENDED, now_s)
        return GuardAction.NONE

    def keep_recording(self, now_s: float) -> None:
        """Record a "keep recording" answer: clear the question and reset what raised it."""
        if self._active_prompt is GuardAction.PROMPT_CALL_ENDED:
            self._is_armed = False
            self._released_since_s = None
        elif self._active_prompt is GuardAction.PROMPT_SOFT_CAP:
            self._next_soft_cap_s = now_s + self._soft_cap_s
        self._active_prompt = None

    def _track_the_call_during_the_soft_cap(self, now_s: float, others_capturing: bool | None) -> None:
        """Note when the call stopped being seen while a soft-cap question is open; an unknown state counts as none."""
        if self._active_prompt is not GuardAction.PROMPT_SOFT_CAP:
            return
        if others_capturing:
            self._call_absent_since_s = None
        elif self._call_absent_since_s is None:
            self._call_absent_since_s = now_s

    def _may_stop_unanswered(self, now_s: float) -> bool:
        """Return whether the open question, unanswered for its whole wait, may stop the recording now."""
        if self._active_prompt is not GuardAction.PROMPT_SOFT_CAP:
            return True
        if self._soft_cap_auto_stop is SoftCapAutoStop.ALWAYS:
            return True
        is_past_the_ceiling = now_s - self._prompted_at_s >= self._auto_stop_after_prompt_s + self._soft_cap_s
        if is_past_the_ceiling:
            return True
        # Waiting for the call to end, which must last the grace period: a call app that reopens its microphone,
        # or a headset switch, drops the capture for a moment.
        if self._call_absent_since_s is None:
            return False
        return now_s - self._call_absent_since_s >= self._grace_s

    def _prompt(self, prompt: GuardAction, now_s: float) -> GuardAction:
        self._active_prompt = prompt
        self._prompted_at_s = now_s
        self._call_absent_since_s = None
        return prompt
