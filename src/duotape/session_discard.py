"""The discard's question and its start: ``duotape discard``, the tray's "Discard…" and the question's buttons.

A discard begins by marking the recording as discarded in the status file, then asking the supervisor for the stop,
whose sequence finishes it. The question is shown and closed through ``SessionDependencies``; the status file is written
directly (``session_state.write_status``). What the discard reads of the session comes from the supervisor at each use
(``SessionForTheDiscard``), and it changes the session only through the supervisor's callbacks.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from duotape.discard import (
    DISCARD_ACTION,
    DISCARD_QUESTION_ACTIONS,
    DISCARD_QUESTION_SUMMARY,
    DISCARDING_ANSWER,
    KEEP_RECORDING_ACTION,
    NOT_THAT_RECORDING_ANSWER,
    TOO_LATE_ANSWER,
    discard_question_body,
)
from duotape.notifications import Urgency
from duotape.obs_stop import GivenUpObs
from duotape.package_data import ICON_RECORDING_WARNING
from duotape.session_dependencies import SessionDependencies
from duotape.session_state import SessionPhase, SessionStatus, write_status

DISCARD_QUESTION_NOTIFICATION_KEY = "discard-question"


@dataclass(frozen=True)
class SessionForTheDiscard:
    """What the discard reads of the session, built anew at each use.

    The flags are copied when it is built; ``status`` is the session's own status object, not a copy.

    Attributes
    ----------
    status
        The session's status, or None before it exists.
    has_a_stop_begun
        Whether a stop was asked for, or the stop sequence has run.
    is_video_active
        Whether OBS was started and asked to record.
    is_video_starting
        Whether OBS is being started.
    given_up_obs
        An OBS asked to record that the start gave up and closed, or None.
    """

    status: SessionStatus | None
    has_a_stop_begun: bool
    is_video_active: bool
    is_video_starting: bool
    given_up_obs: GivenUpObs | None

    @property
    def is_discarding(self) -> bool:
        """Whether a confirmed discard is under way (it is in the status before the stop is asked for)."""
        return self.status is not None and self.status.is_discard_requested


class SessionDiscard:
    """Asks whether to discard the recording, answers ``duotape discard``, and begins a confirmed discard.

    It owns whether the question is on screen. It reads the session through ``read_session`` and changes it only
    through ``adopt_status`` and ``request_stop``. The question's buttons go to ``on_question_action``, the
    supervisor's handler, which hands them back to ``answer_the_discard_question``.

    Parameters
    ----------
    dependencies
        The session's side effects (see ``SessionDependencies``).
    status_file
        The session's status file, where the discard is marked.
    read_session
        Returns what the discard reads of the session now.
    adopt_status
        Makes a status the discard wrote the session's own.
    request_stop
        Asks for the session to stop, and shows that it is stopping.
    on_question_action
        Handles a button of the discard question.
    """

    def __init__(
        self,
        dependencies: SessionDependencies,
        status_file: Path,
        *,
        read_session: Callable[[], SessionForTheDiscard],
        adopt_status: Callable[[SessionStatus], None],
        request_stop: Callable[[], None],
        on_question_action: Callable[[str], None],
    ) -> None:
        self._dependencies = dependencies
        self._status_file = status_file
        self._read_session = read_session
        self._adopt_status = adopt_status
        self._request_stop = request_stop
        self._on_question_action = on_question_action
        self._is_discard_question_shown = False

    def on_discard_request(self, invocation_id: str) -> str:
        """Answer ``duotape discard``: discard this recording, unless it is not the one asked about or it is too late.

        Parameters
        ----------
        invocation_id
            The session unit's invocation ID, which ``duotape discard`` read before it asked its question. Empty
            outside systemd, where it matches a supervisor that runs outside systemd too.

        Returns
        -------
        str
            ``DISCARDING_ANSWER`` when the discard began (or already had), ``NOT_THAT_RECORDING_ANSWER`` when the
            question was about another recording, and ``TOO_LATE_ANSWER`` once a stop that keeps the recording has
            begun, or the start has ended.
        """
        if invocation_id != self._dependencies.invocation_id:
            return NOT_THAT_RECORDING_ANSWER
        if self._read_session().is_discarding:
            return DISCARDING_ANSWER  # asked again while the discard is under way
        has_discard_begun = self._begin_the_discard()
        return DISCARDING_ANSWER if has_discard_begun else TOO_LATE_ANSWER

    def answer_the_discard_question(self, action_id: str) -> None:
        """Handle a button of the discard question: "Discard" discards unless a stop has begun; "Keep recording" closes.

        The question has a handler of its own: its "Keep recording" has the guard prompt's action id, and must not
        answer the guard.

        Parameters
        ----------
        action_id
            ``DISCARD_ACTION`` or ``KEEP_RECORDING_ACTION``.
        """
        if action_id == DISCARD_ACTION:
            self._begin_the_discard()
        elif action_id == KEEP_RECORDING_ACTION:
            self.close_discard_question()

    def _can_still_be_discarded(self) -> bool:
        """Return whether a discard can begin: the recording is starting or recording, and no stop has begun."""
        session = self._read_session()
        if session.status is None or session.has_a_stop_begun:
            return False
        return session.status.phase in (SessionPhase.STARTING, SessionPhase.RECORDING)

    def ask_whether_to_discard(self) -> None:
        """Ask whether to discard the recording, in a critical notification with two buttons; not once a stop began.

        The question never expires and has no default action, so closing it, ignoring it or clicking its body keeps
        recording. It shows no running time, which would go stale while it waits.
        """
        session = self._read_session()
        status = session.status
        if status is None or not self._can_still_be_discarded():
            return
        # The question must not name less than is deleted: while OBS starts, the video may begin before the answer.
        # So a given-up OBS's video is named whenever OBS noted one as the start closed it: whether it is deleted is
        # known only at the end (``obs_stop.find_the_video_of_a_given_up_obs``), and one left undeleted is named then.
        given_up_obs = session.given_up_obs
        has_a_given_up_video = given_up_obs is not None and given_up_obs.has_noted_a_video
        has_video = session.is_video_active or session.is_video_starting or has_a_given_up_video
        self._dependencies.notifier.show(
            DISCARD_QUESTION_NOTIFICATION_KEY,
            DISCARD_QUESTION_SUMMARY,
            discard_question_body(status.started_at, has_video),
            urgency=Urgency.CRITICAL,
            icon=ICON_RECORDING_WARNING,
            actions=DISCARD_QUESTION_ACTIONS,
            on_action=self._on_question_action,
        )
        self._is_discard_question_shown = True

    def _begin_the_discard(self) -> bool:
        """Mark the recording as discarded in the status, then ask for the stop; nothing once a stop has begun.

        The mark is written before the stop is asked for, so that after a crash the after-session step finishes the
        discard instead of keeping the files. A status that cannot be written raises before anything is marked, and
        the recording goes on: a mark held only in memory would turn a later stop by key into a discard.

        Returns
        -------
        bool
            Whether the discard began.
        """
        status = self._read_session().status
        if status is None or not self._can_still_be_discarded():
            return False
        discarded_status = replace(status, is_discard_requested=True)
        write_status(self._status_file, discarded_status)
        self._adopt_status(discarded_status)
        self._request_stop()
        return True

    def close_discard_question(self) -> None:
        """Close the discard question when it is on screen."""
        if not self._is_discard_question_shown:
            return
        self._is_discard_question_shown = False
        self._dependencies.notifier.close(DISCARD_QUESTION_NOTIFICATION_KEY)
