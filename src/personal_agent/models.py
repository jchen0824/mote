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


@dataclass(frozen=True, kw_only=True)
class Resume:
    state: str
    approved_by_call_id: Mapping[str, bool]


def require_finished_output(output: str | Paused) -> str:
    if isinstance(output, Paused):
        raise RuntimeError("The run paused for an approval that this caller cannot give")
    return output
