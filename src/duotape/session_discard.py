"""The discard's question (``duotape discard``, the tray's "Discard…", the question's buttons), start and end.

A discard begins by marking the recording as discarded in the status file, then asking the supervisor for the stop,
whose sequence finishes it (``SessionDiscardEnd``): it stops the recorders, deletes the recording's files and says how
it ended. The question is shown and closed through ``SessionDependencies``; the status file is written directly
(``session_state.write_status``) when the discard begins, and through the supervisor when it ends. What the discard
reads of the session comes from the supervisor at each use (``SessionForTheDiscard``). At its end it marks the session's
own status object as cancelled, and otherwise it changes the session only through the supervisor's callbacks.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Protocol, TypeVar

from duotape.audio_recorder import ME_TRACK, THEM_TRACK
from duotape.discard import (
    DISCARD_ACTION,
    DISCARD_QUESTION_ACTIONS,
    DISCARD_QUESTION_SUMMARY,
    DISCARDING_ANSWER,
    KEEP_RECORDING_ACTION,
    NOT_THAT_RECORDING_ANSWER,
    TOO_LATE_ANSWER,
    DiscardOutcome,
    delete_recording_files,
    discard_end_notice,
    discard_question_body,
    items_moved_during_the_recording,
)
from duotape.notifications import Urgency
from duotape.obs_stop import GivenUpObs, VideoToDiscard, find_the_video_of_a_given_up_obs, stop_obs_for_a_discard
from duotape.package_data import ICON_RECORDING_WARNING
from duotape.runtime_paths import RuntimePaths
from duotape.session_dependencies import SessionDependencies, SessionObsBackend
from duotape.session_state import (
    RECORDING_NOTIFICATION_KEY,
    SessionPhase,
    SessionStatus,
    consume_stop_request,
    write_status,
)

DISCARD_QUESTION_NOTIFICATION_KEY = "discard-question"
# The stop steps a discard shares with a stop that keeps the recording, as the log and the last notification name them.
VIDEO_STOP_STEP = "the video"
AUDIO_RECORDER_STOP_STEP = "the audio recorder"
StopStepResult = TypeVar("StopStepResult")


@dataclass(frozen=True)
class SessionForTheDiscard:
    """What the discard reads of the session, built anew at each use.

    The flags and the stop problems are copied when it is built; ``status`` is the session's own status object, not a
    copy.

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
    obs
        The session's OBS, or None when none was started or the start gave it up (``_close_unused_obs``).
    folder
        The meeting folder, or None before it was made.
    has_the_recorder_started
        Whether the audio recorder was started.
    stop_problems
        The problems the stop names so far, most urgent first.
    """

    status: SessionStatus | None
    has_a_stop_begun: bool
    is_video_active: bool
    is_video_starting: bool
    given_up_obs: GivenUpObs | None
    obs: SessionObsBackend | None
    folder: Path | None
    has_the_recorder_started: bool
    stop_problems: tuple[str, ...]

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


class StopStepRunner(Protocol):
    """Runs one step of the stop sequence; if it fails, logs it and lets the remaining steps run."""

    def __call__(self, step_description: str, step: Callable[[], StopStepResult]) -> StopStepResult | None:
        """Run the step.

        Parameters
        ----------
        step_description
            What the step finishes, for the log and the last notification ("the video", "the audio recorder").
        step
            The step.

        Returns
        -------
        StopStepResult | None
            What the step returned, or None when it failed.
        """
        ...


class SessionDiscardEnd:
    """Finishes a confirmed discard: stops the recorders, deletes the recording's files and says how it ended.

    It reads the session through ``read_session`` at each point that needs it, never earlier: its steps change the
    session (closing an unused OBS forgets it, keeps it as the given-up OBS, or names it as left open). It marks the
    session's own status object as cancelled, and otherwise changes the session only through the supervisor's
    callbacks; it runs the video and recorder steps through ``run_stop_step``, as any stop does.

    Parameters
    ----------
    dependencies
        The session's side effects (see ``SessionDependencies``).
    paths
        The runtime files: the level files and the stop request.
    recordings_dir
        The recordings folder, where OBS writes its video.
    read_session
        Returns what the discard reads of the session now.
    run_stop_step
        Runs one step of the stop sequence, so that a failed step costs none of the others.
    close_health_warnings
        Closes the health warnings on screen.
    show_the_stopping_state
        Shows that the recording is ending ("Discarding…").
    close_unused_obs
        Closes the OBS of a video start that was given up.
    end_the_recorder
        Stops the audio recorder, and returns its exit code, or None when it had to be killed.
    write_the_status
        Writes the session's status to its file.
    hide_tray
        Hides the tray icon.
    stop_serving_the_session_control
        Stops answering ``duotape discard``.
    """

    def __init__(
        self,
        dependencies: SessionDependencies,
        paths: RuntimePaths,
        recordings_dir: Path,
        *,
        read_session: Callable[[], SessionForTheDiscard],
        run_stop_step: StopStepRunner,
        close_health_warnings: Callable[[], None],
        show_the_stopping_state: Callable[[], None],
        close_unused_obs: Callable[[], None],
        end_the_recorder: Callable[[], int | None],
        write_the_status: Callable[[], None],
        hide_tray: Callable[[], None],
        stop_serving_the_session_control: Callable[[], None],
    ) -> None:
        self._dependencies = dependencies
        self._paths = paths
        self._recordings_dir = recordings_dir
        self._read_session = read_session
        self._run_stop_step = run_stop_step
        self._close_health_warnings = close_health_warnings
        self._show_the_stopping_state = show_the_stopping_state
        self._close_unused_obs = close_unused_obs
        self._end_the_recorder = end_the_recorder
        self._write_the_status = write_the_status
        self._hide_tray = hide_tray
        self._stop_serving_the_session_control = stop_serving_the_session_control

    def finish_the_discard(self, started_at: str) -> None:
        """Stop the recorders like any stop, delete the recording's files by their known names, and say how it ended.

        No step moves or copies the video, makes a listening copy or starts a transcription. The health warnings close
        without being reported: they describe a recording that no longer exists. A meeting folder or audio file that
        was moved or renamed while the recorder wrote it is named as left, never called discarded.

        Parameters
        ----------
        started_at
            The recording's start, as its status gives it: OBS's report names this recording's video only if it was
            written since.
        """
        self._close_health_warnings()
        self._show_the_stopping_state()
        stop_the_video = partial(self._stop_the_discards_video, started_at)
        video_to_discard = self._run_stop_step(VIDEO_STOP_STEP, stop_the_video) or VideoToDiscard()
        moved_items: list[str] = []
        if self._read_session().has_the_recorder_started:
            self._run_stop_step(AUDIO_RECORDER_STOP_STEP, self._end_the_recorder)
            folder = self._read_session().folder
            if folder is not None:
                # Looked for before the deletion, which leaves nothing at the old paths either; and only once the
                # recorder ran, since a start that ends before it removes its empty folder itself.
                moved_items = items_moved_during_the_recording(folder)
        outcome = self.delete_the_recordings_files(video_to_discard)
        consume_stop_request(self._paths)
        # Read after every step: the video step, the recorder step and a failed step each may name a problem.
        stop_problems = self._read_session().stop_problems
        # Most urgent first: that OBS may still be recording is in the video's problems, or first in the outcome.
        items_left = [*video_to_discard.problems, *outcome.left_behind, *moved_items, *stop_problems]
        self.announce_the_discard_end(items_left)
        self._hide_tray()
        self._stop_serving_the_session_control()

    def _stop_the_discards_video(self, started_at: str) -> VideoToDiscard:
        """Stop and close OBS for a discard, and find its video, which stays where OBS wrote it.

        Parameters
        ----------
        started_at
            The recording's start, as its status gives it.

        Returns
        -------
        VideoToDiscard
            For the session's OBS, what ``obs_stop.stop_obs_for_a_discard`` decides. For an OBS the start asked to
            record and then gave up on, what ``obs_stop.find_the_video_of_a_given_up_obs`` decides. Nothing when OBS
            was never asked to record.
        """
        session_before_the_close = self._read_session()
        if session_before_the_close.obs is not None and not session_before_the_close.is_video_active:
            # A start that failed during the discard while it started OBS (``_end_a_failed_start``): that OBS is
            # closed as the start closes one it gives up, and a video it may have begun is found as a given-up OBS's.
            self._close_unused_obs()
        recordings_dir = self._recordings_dir
        # Read after the close, which forgets the OBS it closed and may keep it as the given-up OBS.
        session = self._read_session()
        if session.obs is not None:
            return stop_obs_for_a_discard(
                session.obs, started_at=started_at, recordings_dir=recordings_dir, now=self._dependencies.now
            )
        if session.given_up_obs is not None:
            return find_the_video_of_a_given_up_obs(
                session.given_up_obs, recordings_dir=recordings_dir, now=self._dependencies.now()
            )
        return VideoToDiscard()

    def delete_the_recordings_files(self, video_to_discard: VideoToDiscard) -> DiscardOutcome:
        """Delete this recording's files by their known names (see ``discard.delete_recording_files``).

        Parameters
        ----------
        video_to_discard
            Where the video is: deleted there when OBS confirmed its stop, only named when it did not.

        Returns
        -------
        DiscardOutcome
            What was left behind.
        """
        session = self._read_session()
        level_files: list[Path] = []
        if session.has_the_recorder_started:
            # This recording's level files, once its recorder has started: the start deleted the earlier ones.
            level_files = [self._paths.levels_file(THEM_TRACK), self._paths.levels_file(ME_TRACK)]
        return delete_recording_files(
            session.folder,
            video_to_discard.file_to_delete,
            video_left_unconfirmed=video_to_discard.file_left_unconfirmed,
            level_files=level_files,
        )

    def announce_the_discard_end(self, items_left: list[str]) -> None:
        """Write the discard's end to the status as a cancel, and say how it ended.

        Parameters
        ----------
        items_left
            One sentence per item left behind, most urgent first; empty when everything was deleted.
        """
        session = self._read_session()
        status = session.status
        if status is None:
            return
        status.phase = SessionPhase.CANCELLED
        if session.folder is not None and not session.folder.exists():
            status.folder = ""  # `duotape status` must not point at a folder that is gone
        status.warnings = list(items_left)
        self._write_the_status()
        end_notice = discard_end_notice(items_left)
        self._dependencies.notifier.show(
            RECORDING_NOTIFICATION_KEY,
            end_notice.summary,
            end_notice.body,
            urgency=end_notice.urgency,
            icon=end_notice.icon,
        )
