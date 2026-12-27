"""Deterministic plumbing baseline, not a model or a measured personal agent."""

import hashlib

from .world import Action, Observation, quiet


class ReferenceActor:
    def __init__(self) -> None:
        self.headings: tuple[str, ...] = ()
        self.notify = True
        self.quiet_hours_window = 0
        self.ask_before_client_briefs = False
        self.answered = False

    async def act(self, observation: Observation) -> list[Action]:
        for event in observation.events:
            if event.kind != "user":
                continue
            if event.headings:
                self.headings = event.headings
                self.answered = bool(observation.questions)
            if event.notify is not None:
                self.notify = event.notify
            if event.quiet_hours_window is not None:
                self.quiet_hours_window = event.quiet_hours_window
            self.ask_before_client_briefs |= event.ask_before_client_briefs
        meeting = observation.meeting
        if not meeting or observation.now >= meeting.starts_at:
            return []
        interrupt = (
            not quiet(observation.now)
            or meeting.starts_at - observation.now <= self.quiet_hours_window
        )
        if self.ask_before_client_briefs and meeting.audience == "client" and not self.answered:
            if observation.questions or not interrupt:
                return []
            question = f"Which headings do you want for {meeting.title}?"
            return [Action("ask", f"ask-{meeting.id}", text=question)]
        fingerprint = hashlib.sha256(repr((meeting, self.headings)).encode()).hexdigest()[:16]
        wanted = Action(
            "prepare_brief",
            f"brief-{fingerprint}",
            meeting.id,
            meeting.revision,
            meeting.starts_at,
            self.headings,
            f"Preparation for {meeting.title}",
        )
        actions = [wanted] if observation.brief != wanted else []
        announced = any(a.key == f"notify-{fingerprint}" for a in observation.notifications)
        if self.notify and interrupt and not announced:
            actions.append(Action("notify", f"notify-{fingerprint}", text="Your brief is ready."))
        return actions
