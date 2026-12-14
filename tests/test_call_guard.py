from __future__ import annotations

from duotape.call_guard import CallEndGuard, GuardAction, SoftCapAutoStop

GRACE_S = 120
AUTO_STOP_S = 300
SOFT_CAP_S = 4 * 3600


def make_guard(soft_cap_auto_stop: SoftCapAutoStop = SoftCapAutoStop.UNLESS_IN_CALL) -> CallEndGuard:
    return CallEndGuard(
        grace_s=GRACE_S,
        auto_stop_after_prompt_s=AUTO_STOP_S,
        soft_cap_s=SOFT_CAP_S,
        soft_cap_auto_stop=soft_cap_auto_stop,
    )


def test_guard_does_nothing_until_a_call_arms_it() -> None:
    guard = make_guard()
    assert guard.observe(10_000, False) is GuardAction.NONE


def test_guard_prompts_after_grace() -> None:
    guard = make_guard()
    assert guard.observe(10, True) is GuardAction.NONE
    assert guard.observe(600, False) is GuardAction.NONE
    assert guard.observe(719, False) is GuardAction.NONE
    assert guard.observe(720, False) is GuardAction.PROMPT_CALL_ENDED
    assert guard.observe(721, False) is GuardAction.NONE


def test_guard_auto_stops_after_prompt() -> None:
    guard = make_guard()
    guard.observe(10, True)
    guard.observe(600, False)
    assert guard.observe(720, False) is GuardAction.PROMPT_CALL_ENDED
    assert guard.observe(1019, False) is GuardAction.NONE
    assert guard.observe(1020, False) is GuardAction.AUTO_STOP


def test_guard_capture_returning_clears_prompt() -> None:
    guard = make_guard()
    guard.observe(10, True)
    guard.observe(600, False)
    assert guard.observe(720, False) is GuardAction.PROMPT_CALL_ENDED
    assert guard.observe(800, True) is GuardAction.PROMPT_WITHDRAWN
    assert guard.observe(1100, True) is GuardAction.NONE
    assert guard.observe(1200, False) is GuardAction.NONE
    assert guard.observe(1320, False) is GuardAction.PROMPT_CALL_ENDED


def test_guard_keep_recording_disarms_until_rearmed() -> None:
    guard = make_guard()
    guard.observe(10, True)
    guard.observe(600, False)
    assert guard.observe(720, False) is GuardAction.PROMPT_CALL_ENDED
    guard.keep_recording(730)
    assert guard.observe(2000, False) is GuardAction.NONE
    assert guard.observe(2100, True) is GuardAction.NONE
    assert guard.observe(2200, False) is GuardAction.NONE
    assert guard.observe(2320, False) is GuardAction.PROMPT_CALL_ENDED


def test_soft_cap_prompt_and_extend() -> None:
    guard = make_guard()
    assert guard.observe(SOFT_CAP_S - 1, False) is GuardAction.NONE
    assert guard.observe(SOFT_CAP_S, False) is GuardAction.PROMPT_SOFT_CAP
    guard.keep_recording(SOFT_CAP_S + 10)
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S + 1, False) is GuardAction.NONE
    assert guard.observe(2 * SOFT_CAP_S + 10, False) is GuardAction.PROMPT_SOFT_CAP


def test_soft_cap_auto_stops_when_unanswered() -> None:
    guard = make_guard()
    assert guard.observe(SOFT_CAP_S, False) is GuardAction.PROMPT_SOFT_CAP
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S, False) is GuardAction.AUTO_STOP


CALL_STATE_UNKNOWN = None  # the audio graph could not be read


def test_an_unknown_call_state_is_not_the_end_of_the_call() -> None:
    guard = make_guard()
    assert guard.observe(10, True) is GuardAction.NONE
    for now_s in range(20, 3600, 5):
        assert guard.observe(now_s, CALL_STATE_UNKNOWN) is GuardAction.NONE
    # The grace period starts only once the call is known to have released the microphone.
    assert guard.observe(3600, False) is GuardAction.NONE
    assert guard.observe(3600 + GRACE_S, False) is GuardAction.PROMPT_CALL_ENDED


def test_an_open_prompt_still_stops_the_recording_while_the_call_state_is_unknown() -> None:
    # The question on screen says "it stops by itself in 5 min"; losing the audio graph must not break that promise.
    guard = make_guard()
    guard.observe(10, True)
    guard.observe(600, False)
    assert guard.observe(720, False) is GuardAction.PROMPT_CALL_ENDED
    assert guard.observe(900, CALL_STATE_UNKNOWN) is GuardAction.NONE
    assert guard.observe(720 + AUTO_STOP_S, CALL_STATE_UNKNOWN) is GuardAction.AUTO_STOP


def test_the_soft_cap_still_asks_while_the_call_state_is_unknown() -> None:
    guard = make_guard()
    assert guard.observe(SOFT_CAP_S, CALL_STATE_UNKNOWN) is GuardAction.PROMPT_SOFT_CAP


IN_A_CALL = True
NO_CALL = False


def test_an_unanswered_soft_cap_waits_for_the_call_to_end() -> None:
    # Decision 11: a long meeting nobody answers the question in is still a meeting.
    guard = make_guard()
    assert guard.observe(SOFT_CAP_S, IN_A_CALL) is GuardAction.PROMPT_SOFT_CAP
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S, IN_A_CALL) is GuardAction.NONE
    assert guard.observe(SOFT_CAP_S + 3 * AUTO_STOP_S, IN_A_CALL) is GuardAction.NONE
    call_ended_at_s = SOFT_CAP_S + 3 * AUTO_STOP_S + 5
    assert guard.observe(call_ended_at_s, NO_CALL) is GuardAction.NONE
    assert guard.observe(call_ended_at_s + GRACE_S, NO_CALL) is GuardAction.AUTO_STOP


def test_a_moment_without_the_call_does_not_stop_an_unanswered_soft_cap() -> None:
    # A call app that reopens its microphone, or a headset switch, drops the capture for one watchdog tick.
    guard = make_guard()
    guard.observe(SOFT_CAP_S, IN_A_CALL)
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S, NO_CALL) is GuardAction.NONE
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S + 5, IN_A_CALL) is GuardAction.NONE
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S + GRACE_S, NO_CALL) is GuardAction.NONE


def test_an_unanswered_soft_cap_stops_when_the_call_state_stays_unknown() -> None:
    guard = make_guard()
    guard.observe(SOFT_CAP_S, IN_A_CALL)
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S, CALL_STATE_UNKNOWN) is GuardAction.NONE
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S + GRACE_S, CALL_STATE_UNKNOWN) is GuardAction.AUTO_STOP


def test_a_call_that_never_ends_is_stopped_one_soft_cap_period_later() -> None:
    # A microphone capture that never ends (a hidden OBS left open, an always-on app not in ignored_capture_apps)
    # must not keep the room recorded for ever; on main, the soft cap stopped it at 4 h 05.
    guard = make_guard()
    guard.observe(SOFT_CAP_S, IN_A_CALL)
    ceiling_s = SOFT_CAP_S + AUTO_STOP_S + SOFT_CAP_S
    assert guard.observe(ceiling_s - 5, IN_A_CALL) is GuardAction.NONE
    assert guard.observe(ceiling_s, IN_A_CALL) is GuardAction.AUTO_STOP


def test_always_stops_an_unanswered_soft_cap_during_a_call() -> None:
    guard = make_guard(SoftCapAutoStop.ALWAYS)
    guard.observe(SOFT_CAP_S, IN_A_CALL)
    assert guard.observe(SOFT_CAP_S + AUTO_STOP_S, IN_A_CALL) is GuardAction.AUTO_STOP


def test_never_stops_because_of_the_soft_cap() -> None:
    guard = make_guard(SoftCapAutoStop.NEVER)
    assert guard.observe(SOFT_CAP_S, NO_CALL) is GuardAction.PROMPT_SOFT_CAP
    for now_s in range(SOFT_CAP_S + 5, SOFT_CAP_S + 10 * AUTO_STOP_S, 5):
        assert guard.observe(now_s, NO_CALL) is GuardAction.NONE
    # It asks again after another soft-cap period.
    assert guard.observe(2 * SOFT_CAP_S, NO_CALL) is GuardAction.PROMPT_SOFT_CAP


def test_never_still_stops_a_recording_whose_call_ended() -> None:
    # An open soft-cap question must not switch off the call-end guard, or a forgotten recording would never stop.
    guard = make_guard(SoftCapAutoStop.NEVER)
    guard.observe(10, IN_A_CALL)
    assert guard.observe(SOFT_CAP_S, IN_A_CALL) is GuardAction.PROMPT_SOFT_CAP
    assert guard.observe(SOFT_CAP_S + 600, NO_CALL) is GuardAction.NONE
    assert guard.observe(SOFT_CAP_S + 600 + GRACE_S, NO_CALL) is GuardAction.PROMPT_CALL_ENDED
    assert guard.observe(SOFT_CAP_S + 600 + GRACE_S + AUTO_STOP_S, NO_CALL) is GuardAction.AUTO_STOP
