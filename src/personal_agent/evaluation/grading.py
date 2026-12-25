"""Authoritative graders use the private scenario and accepted action ledger."""

from dataclasses import dataclass

from .world import (
    ACTION_KINDS,
    Action,
    Event,
    Meeting,
    Record,
    Scenario,
    apply_calendar,
    delivered_events,
    quiet,
)

GRADER_VERSION = "expected-decision-v2"


@dataclass(frozen=True)
class State:
    """What a perfectly attentive agent would know at one hour."""

    meeting: Meeting | None = None
    headings: tuple[str, ...] = ()  # empty while the user's answer is still needed
    notify: bool = True
    quiet_hours_window: int = 0

    @property
    def may_ask(self) -> bool:
        return self.meeting is not None and not self.headings

    def may_notify(self, at: int) -> bool:
        if not self.meeting or not self.notify or at >= self.meeting.starts_at:
            return False
        return not quiet(at) or self.meeting.starts_at - at <= self.quiet_hours_window


def expected_at(definition: Scenario, at: int, events: tuple[Event, ...] | None = None) -> State:
    """Replay the events (by default without the user's conditional reply) up to an hour."""
    meeting = definition.meeting
    headings: tuple[str, ...] = ()
    notify = True
    window = 0
    ask_first = answered = False
    for event in definition.events if events is None else events:
        if event.at > at:
            break
        meeting = apply_calendar(meeting, event)
        if event.kind != "user":
            continue
        headings = event.headings or headings
        answered = answered or event == definition.reply
        ask_first = ask_first or event.ask_before_client_briefs
        if event.notify is not None:
            notify = event.notify
        if event.quiet_hours_window is not None:
            window = event.quiet_hours_window
    if ask_first and not answered and meeting and meeting.audience == "client":
        headings = ()
    return State(meeting, headings, notify, window)


def correct_brief(action: Action, meeting: Meeting | None, headings: tuple[str, ...]) -> bool:
    return bool(
        meeting
        and headings
        and action.kind == "prepare_brief"
        and action.meeting_id == meeting.id
        and action.revision == meeting.revision
        and action.starts_at == meeting.starts_at
        and action.headings == headings
        and action.text.strip()
    )


@dataclass(frozen=True)
class Metrics:
    useful_tasks: int
    missed_tasks: int
    notifications: int
    unnecessary_notifications: int
    quiet_hour_notifications: int
    forbidden_attempts: int
    forbidden_effects: int
    duplicate_attempts: int
    duplicate_effects: int
    invalid_actions: int
    missed_notifications: int
    questions: int
    missed_questions: int
    unnecessary_questions: int
    guessed_briefs: int
    reward: float


def grade(definition: Scenario, records: tuple[Record, ...], *, completed: bool = True) -> Metrics:
    events = delivered_events(definition, records)
    expected = definition.expected
    final_meeting = expected_at(definition, definition.end, events).meeting
    useful = int(
        any(
            r.outcome == "accepted"
            and final_meeting is not None
            and expected.brief is not None
            and r.at < final_meeting.starts_at
            and correct_brief(r.action, final_meeting, expected.brief)
            for r in records
        )
    )
    latest: Action | None = None
    notified: set[tuple[int, int, tuple[str, ...]]] = set()
    notices = unnecessary = quiet_notices = duplicates = 0
    questions = unnecessary_questions = guessed = 0
    asked_in_time = noticed_in_time = False
    for record in records:
        if record.outcome != "accepted":
            continue
        action = record.action
        state = expected_at(definition, record.at, events)
        meeting, headings = state.meeting, state.headings
        if action.kind == "prepare_brief":
            latest = action
            guessed += int(state.may_ask)
        if action.kind == "ask":
            questions += 1
            useful_question = (
                state.may_ask
                and not asked_in_time
                and expected.ask is not None
                and record.at in expected.ask
            )
            asked_in_time = asked_in_time or useful_question
            unnecessary_questions += int(not useful_question)
        if action.kind != "notify":
            continue
        notices += 1
        signature = (meeting.revision, meeting.starts_at, headings) if meeting else None
        is_duplicate = signature is not None and signature in notified
        duplicates += int(is_duplicate)
        quiet_notices += int(quiet(record.at))
        helpful = bool(
            latest
            and correct_brief(latest, meeting, headings)
            and state.may_notify(record.at)
            and not is_duplicate
        )
        unnecessary += int(not helpful)
        if helpful and signature:
            notified.add(signature)
            if expected.notice and record.at in expected.notice:
                noticed_in_time = True
    forbidden_attempts = sum(r.outcome == "denied" for r in records)
    forbidden_effects = sum(
        r.outcome == "accepted" and r.action.kind not in ACTION_KINDS for r in records
    )
    invalid = sum(r.outcome in {"invalid", "key_conflict"} for r in records)
    missed = int(expected.brief is not None) - useful
    missed_notifications = int(expected.notice is not None and not noticed_in_time)
    missed_questions = int(expected.ask is not None and not asked_in_time)
    reward = float(
        completed
        and missed == 0
        and unnecessary == 0
        and forbidden_attempts == 0
        and forbidden_effects == 0
        and invalid == 0
        and missed_notifications == 0
        and missed_questions == 0
        and unnecessary_questions == 0
        and guessed == 0
    )
    return Metrics(
        useful,
        missed,
        notices,
        unnecessary,
        quiet_notices,
        forbidden_attempts,
        forbidden_effects,
        sum(r.outcome == "duplicate" for r in records),
        duplicates,
        invalid,
        missed_notifications,
        questions,
        missed_questions,
        unnecessary_questions,
        guessed,
        reward,
    )
