"""Every mix of grant, approval, job, goal and argument states, against the written rules.

`refusal` restates the order in docs/event-driven.md; it does not read control.py. A host
command stands for every tool the host runs, and nothing may reach it unless each rule agrees.
The rows are written straight into each state, so the approval model has no steps to check.
"""

import asyncio
import itertools
import re
from collections import Counter
from datetime import UTC, datetime
from typing import NamedTuple

import pytest
from sqlalchemy import insert, select
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control, store
from personal_agent.tools import HostCommand, ToolSpec, denied_argument

GOOD, BAD = {"args": ["--id=7"]}, {"args": ["--id=7", "--force"]}
COMMAND = HostCommand("post", ("/bin/false",), (re.compile("--id=[0-9]+"),), 1, 1, ())
SOON = datetime(2030, 1, 1, tzinfo=UTC)


class Case(NamedTuple):
    bound: bool  # to a goal, or a plain task
    state: str  # of the job, or of the goal it is bound to
    effect: str
    # The tool's grant rule, and the one grant the operator gave.
    grant: str
    granted: str
    # The tool's approval rule, and the approval the call carries.
    approval: str
    carries: str
    arguments: str


JOBS = [(False, "running"), (False, "failed")] + [
    (True, state) for state in ("running", "failed", "goal paused", "newer revision")
]
GRANTS = [("none", "nothing")] + [
    (rule, given)
    for rule in ("goal", "global")
    for given in ("nothing", "this goal", "another goal", "everywhere", "another tool")
]
APPROVALS = [("never", "nothing")] + [
    ("always", carries)
    for carries in (
        "nothing",
        "approved",
        "pending",
        "denied",
        "for another job",
        "for another tool",
        "for other arguments",
    )
]
CASES = [
    Case(*job, effect, *grant, *approval, arguments)
    for job, effect, grant, approval, arguments in itertools.product(
        JOBS,
        ("external", "none"),
        GRANTS,
        APPROVALS,
        ("allowed", "not allowed"),
    )
    if job[0] or grant[1] != "this goal"
]


def refusal(case: Case) -> str | None:
    """The first rule in docs/event-driven.md that refuses this call, or None if it may run."""
    covers = {"everywhere"}
    if case.grant == "goal" and case.bound:
        covers.add("this goal")
    if case.state == "failed":
        return "denied_inactive_job"
    if case.state == "goal paused":
        return "denied_paused"
    if case.state == "newer revision":
        return "denied_stale"
    if case.grant != "none" and case.granted not in covers:
        return "denied_permission"
    if case.approval == "always" and case.carries != "approved":
        return "denied_approval_required"
    if case.arguments == "not allowed":
        return "denied_argument_not_allowed"
    return None


def rows(number: int, case: Case):
    """The rows behind one case. Each case has its own tool, so its grants are its own too."""
    tool, goal = f"tool-{number}", f"goal-{number}"
    arguments = GOOD if case.arguments == "allowed" else BAD
    yield (
        store.jobs,
        {
            "id": f"job-{number}",
            "request_key": f"job-{number}",
            "prompt": "Post it",
            "due_at": SOON,
            "status": "failed" if case.state == "failed" else "running",
            "attempts": 1,
        },
    )
    if case.bound:
        yield (
            control.goals,
            {
                "id": goal,
                "resource_id": "meeting-1",
                "instructions": "Post it",
                "headings": ["Status"],
                "active": case.state != "goal paused",
                "revision": 2 if case.state == "newer revision" else 1,
                "starts_at": SOON,
            },
        )
        yield control.bindings, {"job_id": f"job-{number}", "goal_id": goal, "revision": 1}
    if case.granted != "nothing":
        yield (
            control.grants,
            {
                "id": f"grant-{number}",
                "tool": f"other-{number}" if case.granted == "another tool" else tool,
                "goal_id": {"this goal": goal, "another goal": "other"}.get(case.granted),
            },
        )
    if case.carries != "nothing":
        approved = {"args": ["--id=8"]} if case.carries == "for other arguments" else arguments
        yield (
            store.approvals,
            {
                "id": f"approval-{number}",
                "job_id": "other" if case.carries == "for another job" else f"job-{number}",
                "pause_id": f"pause-{number}",
                "call_id": "call_1",
                "tool": f"other-{number}" if case.carries == "for another tool" else tool,
                "arguments": approved,
                "arguments_hash": store.arguments_hash(approved),
                "decision": case.carries if case.carries in ("pending", "denied") else "approved",
            },
        )


@pytest.mark.integration
@pytest.mark.untraced
def test_a_tool_runs_only_when_every_rule_allows_it(database):
    ran: Counter[int] = Counter()

    async def scenario():
        engine = create_async_engine(database)
        turns = asyncio.Semaphore(5)

        async def call(number, case):
            async def execute(arguments):
                ran[number] += 1
                return {"exit_code": 0}

            spec = ToolSpec(
                f"tool-{number}",
                "post",
                "host_cli",
                case.effect,
                case.approval,
                case.grant,
                "arguments",
            )
            async with turns:
                await control.invoke_tool(
                    engine,
                    f"job-{number}",
                    spec,
                    dict(GOOD if case.arguments == "allowed" else BAD),
                    executor=execute,
                    validate=lambda arguments: denied_argument(COMMAND, arguments),
                    approval_id=None if case.carries == "nothing" else f"approval-{number}",
                )

        try:
            seeds = {table: [] for table in (store.jobs, control.goals, control.bindings)}
            seeds |= {control.grants: [], store.approvals: []}
            other = Case(True, "running", "none", "none", "nothing", "never", "nothing", "")
            for table, row in rows(-1, other):
                if table is not control.bindings:
                    seeds[table].append(row | {"id": "other"})
            for number, case in enumerate(CASES):
                for table, row in rows(number, case):
                    seeds[table].append(row)
            async with engine.begin() as connection:
                for table, values in seeds.items():
                    await connection.execute(insert(table), values)
            await asyncio.gather(*(call(*numbered) for numbered in enumerate(CASES)))
            async with engine.connect() as connection:
                attempts = (await connection.execute(select(control.attempts))).mappings().all()
                effects = (await connection.scalars(select(control.effects.c.job_id))).all()
            return attempts, Counter(effects)
        finally:
            await engine.dispose()

    attempts, effects = asyncio.run(scenario())
    outcomes = {row["job_id"]: row["outcome"] for row in attempts}
    assert len(attempts) == len(outcomes) == len(CASES), "one call leaves one audit row"
    wrong = []
    for number, case in enumerate(CASES):
        refused = refusal(case)
        allowed = "read" if case.effect == "none" else "accepted"
        expected = (
            refused or allowed,
            int(refused is None),
            int(refused is None and allowed != "read"),
        )
        got = (outcomes[f"job-{number}"], ran[number], effects[f"job-{number}"])
        if got != expected:
            wrong.append(f"{case}: expected (outcome, runs, effects) {expected}, got {got}")
    assert not wrong, f"{len(wrong)} of {len(CASES)} cases differ:\n" + "\n".join(wrong[:5])
