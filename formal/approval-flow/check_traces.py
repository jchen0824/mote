"""Check the job steps that real runs took against ApprovalFlow.tla.

    uv run python formal/approval-flow/check_traces.py test-results/step-logs
    uv run python formal/approval-flow/check_traces.py          # the examples alone

In each test's database, the triggers in tests/job_trace.py record the state every
transaction left a job in, and every tool call. The `database` fixture saves them to one
file per test. `name_steps` works out which step each change was, every job becomes one
trace, and TLC looks for a run of the model that takes the same steps and is in the
recorded state after each.

Every run also checks the EXAMPLES below: two allowed traces, and one per rule the model
must enforce, broken at a known step. A checker that accepts a forbidden trace, or stops
it at another step, fails.

Exit 0: the model allows every logged step and stopped every forbidden example where it
should. Exit 1: a real run took a step the model forbids (printed). Exit 2: the check
itself could not be trusted: an example went wrong, TLC failed, there were no logs, or
the logs never exercised one of the steps in MUST_LOG.
"""

from __future__ import annotations

import argparse
import copy
import json
import re
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

from check import HERE, PROPERTIES, Drift, read_guards, tla_jar, tlc

Line = dict[str, Any]
WORKERS = 3

# How control.invoke_tool's outcomes map to the model; anything else is a refusal by a
# check the model leaves out, such as a missing grant or a tool's own policy.
OUTCOMES = {
    "accepted": "ran",
    "duplicate": "ran",
    "read": "ran",
    "timeout": "ran",
    "failed_tool_error": "ran",
    "denied_approval_required": "refused",
    "denied_inactive_job": "inactive",
}

# A passing run must have recorded each of these at least once, or it proves too little.
MUST_LOG = (
    "start",
    "start after a lost worker",
    "pause",
    "decide: approved",
    "decide: denied",
    "call: approved tool ran",
    "call: refused without its approval",
    "call: tool needing no approval",
    "complete",
    "answer",
    "fail",
    "fail after the answer",
    "retry",
    "stop",
)


class Trace(NamedTuple):
    name: str
    lines: list[Line]


def name_steps(changes: list[Line]) -> list[Line]:
    """Name each recorded change of one job by comparing the job before and after it.

    A change that is no step of the model is named "unknown", which the model never allows.
    """
    steps: list[Line] = []
    before: Line | None = None
    attempts: dict[int, int] = {}  # by the worker session that started each
    for line in changes:
        if "call" in line:
            seen = {"needs_approval": False, "approval_id": None, "arguments_hash": ""}
            steps.append({**line, "step": "call", **seen, **line["call"]})
        elif before is None and line["status"] == "queued":
            pass  # enqueued, which is where the model starts
        elif before is None:
            steps.append({**line, "step": "unknown"})
        elif line["status"] != "completed" and all(
            line[key] == before[key]
            for key in ("status", "attempts", "saved_pause_id", "approvals")
        ):
            pass  # a new prompt or due time, which the model leaves out
        else:
            steps.append({**line, **_name_change(before, line, attempts)})
        before = line
    return steps


def _name_change(before: Line, after: Line, attempts: dict[int, int]) -> Line:
    session = after["session"]
    if after["attempts"] > before["attempts"]:
        attempts[session] = after["attempts"]
        return {"step": "start", "attempt": after["attempts"]}
    decisions = {row["id"]: row["decision"] for row in before["approvals"]}
    for row in after["approvals"]:
        if row["decision"] != decisions.get(row["id"], row["decision"]):
            approve = row["decision"] == "approved"
            return {"step": "decide", "approval_id": row["id"], "approve": approve}
    # store.record_answer runs outside the worker's session, so it gets the latest attempt.
    by_worker = session in attempts
    attempt = attempts.get(session, after["attempts"])
    match before["status"], after["status"]:
        case "running", "waiting_approval":
            return {"step": "pause", "attempt": attempt}
        case "failed", "queued":
            return {"step": "retry"}
        case "completed", "completed":
            return {"step": "fail" if after["error"] else "complete", "attempt": attempt}
        case _, "completed":
            return {"step": "complete" if by_worker else "answer", "attempt": attempt}
        case _, "failed":
            return {"step": "fail", "attempt": attempt} if by_worker else {"step": "stop"}
    return {"step": "unknown"}


def read_logs(directory: Path) -> list[Trace]:
    """One trace per job that took a step, in the order its steps happened."""
    traces = []
    for path in sorted(directory.glob("*.jsonl")):
        by_job: dict[str, list[Line]] = {}
        for text in path.read_text().splitlines():
            line = json.loads(text)
            by_job.setdefault(line["job_id"], []).append(line)
        for number, lines in enumerate(by_job.values(), 1):
            if steps := name_steps(lines):
                traces.append(Trace(f"{path.stem}, job {number}", steps))
    return traces


def kinds(trace: Trace) -> list[str]:
    """Name each step of a trace the way MUST_LOG does."""
    named = []
    running = False
    for line in trace.lines:
        step = line["step"]
        if step == "start" and running:
            step = "start after a lost worker"
        elif step == "fail" and "answer" in named:
            step = "fail after the answer"
        elif step == "decide":
            step = "decide: approved" if line["approve"] else "decide: denied"
        elif step == "call":
            outcome = OUTCOMES.get(line["outcome"], "other")
            if not line["needs_approval"]:
                step = "call: tool needing no approval"
            elif outcome == "ran":
                step = "call: approved tool ran"
            elif outcome == "refused":
                step = "call: refused without its approval"
            else:
                step = "call: refused by another check"
        named.append(step)
        running = line["status"] == "running"
    return named


# --- A trace as TLA+ ---------------------------------------------------------------


def tla(value: object) -> str:
    """Write a Python value as a TLA+ expression."""
    match value:
        case bool():
            return "TRUE" if value else "FALSE"
        case int():
            return str(value)
        case str():
            return json.dumps(value)
        case dict():
            return "[" + ", ".join(f"{key} |-> {tla(item)}" for key, item in value.items()) + "]"
        case set():
            return "{" + ", ".join(tla(item) for item in sorted(value)) + "}"
        case list():
            return "<<" + ", ".join(tla(item) for item in value) + ">>"
    raise TypeError(f"no TLA+ form for {value!r}")


class Numbering:
    """The model's small names for one trace's call ids, arguments and approval rows.

    Rows are numbered as `Slot` in ApprovalFlow.tla numbers them: pause by pause, and by
    call id within a pause.
    """

    def __init__(self, lines: list[Line]) -> None:
        self.calls: dict[str, int] = {}
        self.arguments: dict[tuple[str, str], str] = {}
        self.rows: dict[str, int] = {}
        for line in lines:
            new = [row for row in line["approvals"] if row["id"] not in self.rows]
            for row in new:
                self.calls.setdefault(row["call_id"], len(self.calls) + 1)
            for row in sorted(new, key=lambda row: self.calls[row["call_id"]]):
                self.rows[row["id"]] = len(self.rows) + 1

    def args(self, tool: str, arguments_hash: str) -> str:
        """An approval covers a tool and its arguments, so the model's value is the pair."""
        return self.arguments.setdefault((tool, arguments_hash), f"args{len(self.arguments) + 1}")


def step(line: Line, names: Numbering) -> dict[str, object]:
    approvals = sorted(line["approvals"], key=lambda row: names.rows[row["id"]])
    saved = line["saved_pause_id"]
    return {
        "step": line["step"],
        "attempt": line.get("attempt", 0),
        # 0 is the model's NoId: no approval id, or one that names no row of this job.
        "row": names.rows.get(line.get("approval_id") or "", 0),
        "approve": line.get("approve", False),
        "needsApproval": line.get("needs_approval", False),
        "args": names.args(line["tool"], line["arguments_hash"]) if "tool" in line else "none",
        "outcome": OUTCOMES.get(line.get("outcome", ""), "other"),
        "status": line["status"],
        "hasSaved": saved is not None,
        "saved": {names.rows[row["id"]] for row in approvals if row["pause_id"] == saved},
        "rows": [
            {
                "call": names.calls[row["call_id"]],
                "args": names.args(row["tool"], row["arguments_hash"]),
                "decision": row["decision"],
            }
            for row in approvals
        ],
    }


def stops(jar: Path, traces: list[Trace]) -> list[int | None]:
    """Where the model stopped each trace: the index of the step it refused, or None."""
    numberings = [Numbering(trace.lines) for trace in traces]
    steps = [
        [step(line, names) for line in trace.lines]
        for trace, names in zip(traces, numberings, strict=True)
    ]
    rows = max(1, *(len(names.rows) for names in numberings))
    arguments = max(1, *(len(names.arguments) for names in numberings))
    constants = {
        "Workers": tla(set(range(1, WORKERS + 1))),
        "Calls": tla(set(range(1, rows + 1))),
        "Args": tla({f"args{number}" for number in range(1, arguments + 1)}),
        "MaxRequests": str(rows),
        # Every start may follow a crash, a lost session, or both.
        "MaxFaults": str(2 * max(len(trace.lines) for trace in traces)),
        "NoWorker": "NoWorker",
        # The intended design, whatever the source says; see TraceApprovalFlow.tla.
        **{name: tla(name.startswith("Guard")) for name in read_guards()},
        # Tests repeat call ids on purpose.
        "AssumeFreshCallIds": "FALSE",
    }
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        for module in ("ApprovalFlow.tla", "TraceApprovalFlow.tla"):
            shutil.copy(HERE / module, work)
        body = ",\n".join(tla(trace) for trace in steps)
        (work / "TraceData.tla").write_text(
            f"---- MODULE TraceData ----\nTraces == <<\n{body}\n>>\n====\n"
        )
        (work / "TraceApprovalFlow.cfg").write_text(
            "\n".join(
                [
                    "SPECIFICATION TraceSpec",
                    "CONSTANTS",
                    *(f"    {name} = {value}" for name, value in constants.items()),
                    "INVARIANTS",
                    *(f"    {name}" for name in ("TypeOK", *PROPERTIES, "Progress")),
                    "CHECK_DEADLOCK FALSE",
                ]
            )
            + "\n"
        )
        output = tlc(jar, work, "TraceApprovalFlow")
    if "Model checking completed. No error has been found." not in output:
        raise Drift(f"TLC did not finish the traces:\n{output}")
    reached = [0] * len(traces)
    for trace_number, at in re.findall(r'<<"AT", (\d+), (\d+)>>', output):
        reached[int(trace_number) - 1] = max(reached[int(trace_number) - 1], int(at))
    return [
        None if at == len(trace.lines) + 1 else at - 1
        for at, trace in zip(reached, traces, strict=True)
    ]


# --- Examples the checker must judge correctly -------------------------------------


def _example() -> list[Line]:
    """Two identical calls pause; one is denied and one approved; the job resumes."""

    def line(name: str, status: str, first: str, second: str, **details: object) -> Line:
        approvals = [
            {
                "id": id_,
                "pause_id": "pause",
                "call_id": f"call-{id_}",
                "tool": "save_brief",
                "arguments_hash": "same",
                "decision": decision,
            }
            for id_, decision in (("first", first), ("second", second))
            if decision
        ]
        saved = "pause" if approvals and status != "completed" else None
        return {
            "job_id": "example",
            "step": name,
            **details,
            "status": status,
            "saved_pause_id": saved,
            "approvals": approvals,
        }

    call = {
        "tool": "save_brief",
        "arguments_hash": "same",
        "needs_approval": True,
        "approval_id": "second",
        "outcome": "accepted",
    }
    return [
        line("start", "running", "", "", attempt=1),
        line("pause", "waiting_approval", "pending", "pending", attempt=1),
        line("decide", "waiting_approval", "denied", "pending", approval_id="first", approve=False),
        line("decide", "queued", "denied", "approved", approval_id="second", approve=True),
        line("start", "running", "denied", "approved", attempt=2),
        line("call", "running", "denied", "approved", **call),
        line("complete", "completed", "denied", "approved", attempt=2),
    ]


def _denied_call_runs(lines: list[Line]) -> None:
    lines[5]["approval_id"] = "first"


def _call_runs_without_approval_id(lines: list[Line]) -> None:
    lines[5]["approval_id"] = None


def _call_runs_with_other_arguments(lines: list[Line]) -> None:
    lines[5]["arguments_hash"] = "changed"


def _approval_runs_two_calls(lines: list[Line]) -> None:
    lines.insert(6, copy.deepcopy(lines[5]))


def _approved_call_is_refused(lines: list[Line]) -> None:
    lines[5]["outcome"] = "denied_approval_required"


def _call_runs_after_the_job_ended(lines: list[Line]) -> None:
    lines[5], lines[6] = lines[6], {**lines[5], "status": "completed", "saved_pause_id": None}


def _denial_is_overturned(lines: list[Line]) -> None:
    again = copy.deepcopy(lines[2])
    again["approve"] = True
    again["approvals"][0]["decision"] = "approved"
    lines.insert(3, again)


def _denial_is_reopened(lines: list[Line]) -> None:
    for line in lines[3:]:
        line["approvals"][0]["decision"] = "pending"


def _job_is_requeued_while_a_request_is_pending(lines: list[Line]) -> None:
    lines[2]["status"] = "queued"


def _worker_takes_a_waiting_job(lines: list[Line]) -> None:
    start = {**copy.deepcopy(lines[2]), "step": "start", "attempt": 2, "status": "running"}
    lines.insert(3, start)


def _evaluation_stops_a_waiting_job(lines: list[Line]) -> None:
    lines.insert(3, {**copy.deepcopy(lines[2]), "step": "stop", "status": "failed"})


def _finished_job_changes_again(lines: list[Line]) -> None:
    lines.append({**copy.deepcopy(lines[6]), "step": "unknown", "status": "queued"})


def _replaced_worker_saves_its_result(lines: list[Line]) -> None:
    lines.insert(5, {**copy.deepcopy(lines[4]), "attempt": 3})


def _answer_is_saved_before_the_run_ends(lines: list[Line]) -> None:
    lines.insert(6, {**copy.deepcopy(lines[6]), "step": "answer"})


def _failure_after_the_answer_reopens_the_job(lines: list[Line]) -> None:
    _answer_is_saved_before_the_run_ends(lines)
    lines[7].update(step="fail", status="failed")


def _replaced_worker_saves_its_answer(lines: list[Line]) -> None:
    _replaced_worker_saves_its_result(lines)
    lines[7]["step"] = "answer"


# What each forbidden trace shows, the edit that makes it from the allowed one, and the
# index of the step the model must refuse.
FORBIDDEN: dict[str, tuple[Callable[[list[Line]], None], int]] = {
    "a denied call runs": (_denied_call_runs, 5),
    "a call runs with no approval id": (_call_runs_without_approval_id, 5),
    "a call runs with arguments nobody approved": (_call_runs_with_other_arguments, 5),
    "one approval runs two calls": (_approval_runs_two_calls, 6),
    "an approved call is refused": (_approved_call_is_refused, 5),
    "a call runs after its job completed": (_call_runs_after_the_job_ended, 5),
    "a denied request is approved later": (_denial_is_overturned, 3),
    "a denied request goes back to pending": (_denial_is_reopened, 3),
    "a job is requeued with a request pending": (_job_is_requeued_while_a_request_is_pending, 2),
    "a worker takes a job that waits for the operator": (_worker_takes_a_waiting_job, 3),
    "an evaluation stops a job that waits for the operator": (_evaluation_stops_a_waiting_job, 3),
    "a replaced worker saves its result": (_replaced_worker_saves_its_result, 7),
    "a replaced worker saves its answer early": (_replaced_worker_saves_its_answer, 7),
    "a finished job changes again": (_finished_job_changes_again, 7),
    "a failure after the answer reopens the job": (_failure_after_the_answer_reopens_the_job, 7),
}


def examples() -> list[tuple[Trace, int | None]]:
    """Each example with the step it must stop at; None for the allowed ones."""
    answered = _example()
    _answer_is_saved_before_the_run_ends(answered)
    judged: list[tuple[Trace, int | None]] = [
        (Trace("the allowed example", _example()), None),
        (Trace("the allowed example, answered before memory", answered), None),
    ]
    for name, (edit, stop) in FORBIDDEN.items():
        lines = _example()
        edit(lines)
        judged.append((Trace(name, lines), stop))
    return judged


# --- Command line ------------------------------------------------------------------


def explain(trace: Trace, stop: int) -> str:
    """Show the steps up to the one the model refused, which is marked."""
    names = Numbering(trace.lines)
    shown = [f"\nFORBIDDEN STEP in {trace.name} ({trace.lines[0]['job_id']}):"]
    for index, line in enumerate(trace.lines[: stop + 1]):
        details = {
            key: line[key]
            for key in ("attempt", "tool", "approval_id", "approve", "needs_approval", "outcome")
            if key in line
        }
        rows = {row["id"][:8]: row["decision"] for row in line["approvals"]}
        mark = ">>" if index == stop else "  "
        shown.append(f"{mark} {index + 1}. {line['step']} {details} -> {line['status']} {rows}")
    read_as = tla([step(line, names) for line in trace.lines][stop])
    shown.append(f"The model allows no such step here. As the model reads it: {read_as}")
    return "\n".join(shown)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("logs", type=Path, nargs="?", help="directory of *.jsonl files")
    args = parser.parse_args()
    if shutil.which("java") is None:
        print("java not found: install a JDK 11 or newer", file=sys.stderr)
        return 2

    known = examples()
    real = read_logs(args.logs) if args.logs else []
    if args.logs and not real:
        print(f"No recorded steps in {args.logs}; run the integration tests first", file=sys.stderr)
        return 2
    try:
        found = stops(tla_jar(), [trace for trace, _ in known] + real)
    except Drift as drift:
        print(f"TRACE CHECK FAILED TO RUN: {drift}", file=sys.stderr)
        return 2

    for (trace, expected), stop in zip(known, found[: len(known)], strict=True):
        if stop != expected:
            print(f"EXAMPLE MISJUDGED: {trace.name}: stopped at {stop}, expected {expected}")
            return 2
    print(f"The model allows both allowed examples and stops all {len(FORBIDDEN)} forbidden ones:")
    for name in FORBIDDEN:
        print(f"  {name}")
    if not args.logs:
        return 0

    logged = Counter(kind for trace in real for kind in kinds(trace))
    print(f"\nChecked {len(real)} job runs, {sum(logged.values())} steps:")
    for kind, count in sorted(logged.items()):
        print(f"  {count:4} {kind}")
    refused = [
        (trace, stop)
        for trace, stop in zip(real, found[len(known) :], strict=True)
        if stop is not None
    ]
    for trace, stop in refused:
        print(explain(trace, stop))
    if refused:
        print(f"\n{len(refused)} of {len(real)} job runs left the model.")
        return 1
    if missing := [kind for kind in MUST_LOG if not logged[kind]]:
        print(f"\nNo run took: {', '.join(missing)}. The check would miss a bug there.")
        return 2
    print("The model allows every step.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
