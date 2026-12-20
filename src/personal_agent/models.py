from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Literal, TypedDict


class Job(TypedDict):
    id: str
    request_key: str
    prompt: str
    due_at: datetime
    status: Literal["queued", "running", "waiting_approval", "completed", "failed"]
    attempts: int
    result: str | None
    error: str | None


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
