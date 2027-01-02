from collections.abc import Mapping
from dataclasses import dataclass, fields
from datetime import datetime
from typing import Any, Literal, Self


@dataclass(frozen=True, kw_only=True)
class Row:
    """A snapshot of one table row. To change a value, write a new statement."""

    @classmethod
    def from_row(cls, row: Mapping[Any, Any]) -> Self:
        # A query may select more, such as a column of a joined table.
        return cls(**{field.name: row[field.name] for field in fields(cls)})


@dataclass(frozen=True, kw_only=True)
class Job(Row):
    id: str
    request_key: str
    prompt: str
    due_at: datetime
    status: Literal["queued", "running", "waiting_approval", "completed", "failed"]
    attempts: int
    result: str | None = None
    error: str | None = None


@dataclass(frozen=True, kw_only=True)
class PausedRun(Row):
    job_id: str
    pause_id: str
    state: str
    saved_at: datetime


@dataclass(frozen=True, kw_only=True)
class Approval(Row):
    id: str
    job_id: str
    pause_id: str
    call_id: str
    tool: str
    arguments: dict[str, object]
    arguments_hash: str
    decision: Literal["pending", "approved", "denied"]
    created_at: datetime
    decided_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class Goal(Row):
    id: str
    resource_id: str
    instructions: str
    headings: list[str]
    active: bool
    revision: int
    starts_at: datetime | None


@dataclass(frozen=True, kw_only=True)
class Grant(Row):
    id: str
    tool: str
    goal_id: str | None
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class JobBinding(Row):
    job_id: str
    goal_id: str
    revision: int


@dataclass(frozen=True, kw_only=True)
class Event(Row):
    id: str
    goal_id: str
    event_key: str
    payload: dict[str, object]
    decision: str
    job_id: str | None
    received_at: datetime


@dataclass(frozen=True, kw_only=True)
class Effect(Row):
    id: str
    goal_id: str | None
    revision: int | None
    tool: str
    job_id: str
    arguments: dict[str, object]
    result: dict[str, object] | None
    idempotency_key: str
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class ActionAttempt(Row):
    id: str
    job_id: str
    tool: str
    arguments: dict[str, object]
    result: dict[str, object] | None
    outcome: str
    effect_id: str | None
    created_at: datetime


@dataclass(frozen=True, kw_only=True)
class Connector(Row):
    name: str
    config: dict[str, object]
    enabled: bool
    created_at: datetime
    definitions: dict[str, str] | None


@dataclass(frozen=True, kw_only=True)
class PendingCall:
    call_id: str
    tool: str
    arguments: dict[str, object]


@dataclass(frozen=True, kw_only=True)
class Paused:
    state: str
    calls: tuple[PendingCall, ...]

    def __post_init__(self) -> None:
        # The provider's call id is how a resumed run finds each call's approval, so
        # one pause cannot hold it twice. A later pause may reuse it: it gets new rows.
        seen: set[str] = set()
        for call in self.calls:
            if call.call_id in seen:
                raise ValueError(f"The run paused twice on call id {call.call_id}")
            seen.add(call.call_id)


@dataclass(frozen=True, kw_only=True)
class OperatorDecision:
    """The operator's answer to one paused call, under the approval id Mote made for it."""

    approval_id: str
    approved: bool


@dataclass(frozen=True, kw_only=True)
class Resume:
    state: str
    # Keyed by the provider's call id, which the saved run state names, and holding
    # only the approvals made for this pause.
    decided_by_call_id: Mapping[str, OperatorDecision]


def require_finished_output(output: str | Paused) -> str:
    if isinstance(output, Paused):
        raise RuntimeError("The run paused for an approval that this caller cannot give")
    return output


@dataclass(frozen=True, kw_only=True)
class SkillVersion(Row):
    plugin: str
    name: str
    version: int
    description: str
    in_use: bool
    written_by_job: str | None
    created_at: datetime
