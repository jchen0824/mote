"""Random orders of events, approvals, denials and crashes against the real system.

Hypothesis picks the steps; `worker_harness` runs each one on a real worker and real
PostgreSQL; and every rule in `RULES` must hold after each step. `shortest` then cuts a
failure down to the few steps that still break the rule. docs/state-tests.md says what this
covers and what it does not.
"""

import asyncio
import functools
import json
import logging
import os
import traceback
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

import pytest
from agents import MaxTurnsExceeded
from hypothesis import HealthCheck, Phase, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine
from worker_harness import POST, STAMP, TOOLS, Ask, ModelFailed, ServerCall, Worker, install

from personal_agent import control, store
from personal_agent.tools import load_registry

EXAMPLES = int(os.getenv("MOTE_STATE_EXAMPLES", "60"))
STEPS = 30
MEETING = "meeting-1"
BREAKS = 3
# About how many statements and commits a start and a model turn make.
START_STEPS, TURN_STEPS = 24, 12

RUNNABLE = ("queued", "running")


@dataclass(frozen=True)
class Snapshot:
    """Every row that says what a job did or may do, read between two steps."""

    jobs: dict
    paused: dict
    bindings: dict
    approvals: dict
    goals: dict
    grants: list
    effects: list
    attempts: list

    @classmethod
    async def read(cls, engine) -> "Snapshot":
        async with engine.connect() as connection:

            async def rows(table):
                return [dict(row) for row in (await connection.execute(select(table))).mappings()]

            def by(key, found):
                return {row[key]: row for row in found}

            return cls(
                jobs=by("id", await rows(store.jobs)),
                paused=by("job_id", await rows(store.paused_runs)),
                bindings=by("job_id", await rows(control.bindings)),
                approvals=by("id", await rows(store.approvals)),
                goals=by("id", await rows(control.goals)),
                grants=await rows(control.grants),
                effects=await rows(control.effects),
                attempts=await rows(control.attempts),
            )

    def goal_of(self, job_id: str) -> str | None:
        """The goal a job is bound to, or None for a plain task."""
        return self.bindings[job_id]["goal_id"] if job_id in self.bindings else None

    def effect_key(self, job_id: str, tool: str, arguments: dict) -> tuple:
        """What makes two calls the same call: worked out here, not read from Mote's key."""
        binding = self.bindings.get(job_id, {"goal_id": None, "revision": None})
        return _key(binding | {"job_id": job_id, "tool": tool, "arguments": arguments})


def _key(row: dict) -> tuple:
    scope = row["goal_id"] or row["job_id"]
    return (scope, row["revision"], row["tool"], json.dumps(row["arguments"]))


@dataclass
class Step:
    """One step: the rows before and after it, and what reached the MCP server."""

    before: Snapshot
    after: Snapshot
    new_calls: list[tuple[tuple, ServerCall]]
    all_calls: list[tuple[tuple, ServerCall]]
    workers: list[Worker]

    @property
    def new_effects(self) -> list[dict]:
        known = {row["id"] for row in self.before.effects}
        return [row for row in self.after.effects if row["id"] not in known]


def an_external_call_is_recorded_at_most_once(step: Step) -> None:
    recorded = Counter(_key(row) for row in step.after.effects)
    assert all(count == 1 for count in recorded.values()), "a call has two effects"
    answered = Counter(key for key, call in step.all_calls if call.end == "answers")
    assert set(recorded) <= set(answered), "an effect has no answered call behind it"
    # A worker that died may have left its call unrecorded, and a retry repeats that call.
    # Once an effect is recorded, no later step may reach the server for it again.
    certain = Counter(
        key for key, call in step.all_calls if call.end == "answers" and not call.in_doubt
    )
    assert set(certain) <= set(recorded), "an answered call was not recorded"
    assert all(count == 1 for count in certain.values()), "a recorded call ran again"
    already = {_key(row) for row in step.before.effects}
    assert not already & {key for key, _ in step.new_calls}, "a recorded call ran again"


def nothing_runs_without_a_grant(step: Step) -> None:
    ran = [(call.job_id, call.tool) for _, call in step.new_calls]
    ran += [(row["job_id"], row["tool"]) for row in step.new_effects]
    for job_id, tool in ran:
        # An install-wide grant (None) serves every job; a goal's grant only its own.
        allowed = {None, step.before.goal_of(job_id)}
        assert any(
            row["tool"] == tool and row["goal_id"] in allowed for row in step.before.grants
        ), f"{tool} ran without a grant"


def nothing_runs_without_its_own_approval(step: Step) -> None:
    for worker in step.workers:
        ran = Counter(json.dumps(call.arguments) for call in worker.calls if call.tool == POST)
        approved = Counter(
            json.dumps(row["arguments"])
            for row in step.after.approvals.values()
            if row["pause_id"] == worker.pause_id
            and row["job_id"] == worker.job_id
            and row["tool"] == POST
            and row["decision"] == "approved"
        )
        assert ran <= approved, "a call ran more often than the operator approved it"


def a_denial_is_recorded_once(step: Step) -> None:
    denied = Counter(
        (row["job_id"], row["tool"], json.dumps(row["arguments"]))
        for row in step.after.approvals.values()
        if row["decision"] == "denied"
    )
    audited = Counter(
        (row["job_id"], row["tool"], json.dumps(row["arguments"]))
        for row in step.after.attempts
        if row["outcome"] == "denied_by_operator"
    )
    assert denied == audited, "denials and their audit records differ"


def a_decision_is_final(step: Step) -> None:
    for id_, row in step.before.approvals.items():
        now = step.after.approvals.get(id_)
        assert now is not None, "an approval disappeared"
        if row["decision"] == "pending":
            now = now | {"decision": "pending", "decided_at": None}
        assert now == row, "an approval changed after it was made or decided"


def a_waiting_job_is_left_alone(step: Step) -> None:
    for job_id, job in step.after.jobs.items():
        pending = [
            row
            for row in step.after.approvals.values()
            if row["job_id"] == job_id and row["decision"] == "pending"
        ]
        assert (job["status"] == "waiting_approval") == bool(pending), (
            "a job waits for no approval, or an approval waits on a job that went on"
        )
    for job_id, saved in step.before.paused.items():
        # A saved run keeps the prompt and the revision it was paused with.
        was, now = step.before.jobs[job_id], step.after.jobs[job_id]
        assert now["prompt"] == was["prompt"], "an event changed a paused job"
        assert step.after.bindings.get(job_id) == step.before.bindings.get(job_id), (
            "an event moved a paused job to another revision"
        )
        if was["status"] == "waiting_approval":
            assert now["attempts"] == was["attempts"], "a worker picked up a waiting job"
            assert step.after.paused[job_id] == saved, "a waiting job lost its saved run"


def only_a_runnable_job_acts(step: Step) -> None:
    acted = {call.job_id for _, call in step.new_calls}
    acted |= {row["job_id"] for row in step.new_effects}
    for job_id in acted:
        assert step.before.jobs[job_id]["status"] in RUNNABLE, "a job acted while it was not due"
        binding = step.before.bindings.get(job_id)
        assert binding is None or (
            binding["revision"] == step.before.goals[binding["goal_id"]]["revision"]
        ), "a job acted on a revision that an event replaced"
    for job_id, job in step.before.jobs.items():
        if job["status"] == "completed":
            assert step.after.jobs[job_id] == job, "a completed job changed"
            assert job_id not in step.after.paused, "a completed job kept a saved run"


RULES = (
    an_external_call_is_recorded_at_most_once,
    nothing_runs_without_a_grant,
    nothing_runs_without_its_own_approval,
    a_denial_is_recorded_once,
    a_decision_is_final,
    a_waiting_job_is_left_alone,
    only_a_runnable_job_acts,
)


class Call(NamedTuple):
    tool: str
    text: str
    # A provider may send its last call again, under the call id it already used.
    repeats: bool


def step(function):
    """Note the step, so that a failing order can be replayed and cut down."""

    @functools.wraps(function)
    def run(self, **arguments):
        self.steps.append((function.__name__, arguments))
        return function(self, **arguments)

    return run


def deaths(steps: int, one_in: int):
    """The database step to die at, about one time in `one_in`, and None for no death."""
    lives = (one_in - 1) * steps
    return st.integers(0, one_in * steps).map(lambda n: None if n <= lives else n - lives)


arrivals = st.sampled_from(
    ["newer event", "plain task", "newer event", "plain task", "stale event", "repeated event"]
)
servers = st.sampled_from(["answers", "answers", "reports_error", "dies"])
calls = st.lists(
    st.builds(
        Call,
        tool=st.sampled_from([POST, STAMP]),
        text=st.sampled_from(["a", "b"]),
        repeats=st.sampled_from([False, False, False, True]),
    ),
    min_size=1,
    max_size=2,
)
turns = st.one_of(calls, calls, calls, st.sampled_from(["done", "error"]))
picks = st.integers(0, 5)


@dataclass
class World:
    """What outlives one Hypothesis example: the database, the tools and the counts."""

    database: str
    tools: object
    directory: object
    seen: Counter = field(default_factory=Counter)
    # The steps of the last run that broke a rule.
    failed: list[tuple[str, dict]] | None = None


class JobStates(RuleBasedStateMachine):
    def __init__(self, world: World):
        super().__init__()
        self.world = world
        self.asyncio = asyncio.Runner()
        self.engine = create_async_engine(world.database)
        self.live: list[Worker] = []
        self.workers: list[Worker] = []
        self.steps: list[tuple[str, dict]] = []
        self.calls: list[tuple[tuple, ServerCall]] = []
        self.asked: dict[str, list[Ask]] = defaultdict(list)
        self.revision = 0
        self.event = None
        self.arrived = 0
        self.arrived_before = 0
        self.just_arrived = False
        self.breaks = 0
        self.turned_away = False
        self.before: Snapshot | None = None
        self.broken = False

    def do(self, step):
        # Set until the rules have held again, so teardown knows a step failed.
        self.broken = True
        return self.asyncio.run(step)

    @initialize(granted=st.sampled_from(["for the goal", "everywhere", "not yet"]))
    @step
    def a_goal(self, granted):
        async def reset():
            async with self.engine.begin() as connection:
                tables = await connection.scalars(
                    text(
                        "SELECT quote_ident(tablename) FROM pg_tables "
                        "WHERE schemaname = 'public' AND tablename <> 'alembic_version'"
                    )
                )
                await connection.execute(text(f"TRUNCATE {', '.join(tables)} CASCADE"))
            return await control.create_goal(self.engine, MEETING, "Post the changes", ["Status"])

        self.goal = self.do(reset())
        for tool in (POST, STAMP) if granted != "not yet" else ():
            goal = None if granted == "everywhere" else self.goal
            self.do(control.grant(self.engine, tool, goal))

    @invariant()
    def every_rule_holds(self):
        after = self.do(Snapshot.read(self.engine))
        known = {id(call) for _, call in self.calls}
        new = [
            (after.effect_key(call.job_id, call.tool, call.arguments), call)
            for worker in self.workers
            for call in worker.calls
            if id(call) not in known
        ]
        self.calls += new
        if self.before is not None:
            step = Step(self.before, after, new, self.calls, self.workers)
            self.world.seen["steps"] += 1
            for check in RULES:
                check(step)
            audited = len(self.before.attempts)
            self.world.seen.update(
                f"{row['tool']} {row['outcome']}"
                for row in sorted(after.attempts, key=lambda row: row["created_at"])[audited:]
            )
        self.just_arrived = self.arrived > self.arrived_before
        self.arrived_before = self.arrived
        self.before = after
        self.broken = False

    # Events and operator commands

    # Not twice in a row, and at most three open jobs, so the steps go to interleaving them.
    @precondition(
        lambda self: not self.open_jobs() or (not self.just_arrived and self.open_jobs() < 3)
    )
    @rule(what=arrivals)
    @step
    def arrives(self, what):
        self.arrived += 1
        if what == "plain task":
            due = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(minutes=self.arrived)
            self.do(store.enqueue(self.engine, "Post the notes", due, f"plain-{self.arrived}"))
            return
        if what != "repeated event" or self.event is None:
            self.revision += what == "newer event"
            self.event = control.EventInput(
                key=f"event-{self.arrived}",
                source="calendar",
                resource_id=MEETING,
                revision=max(self.revision, 1),
                starts_at=datetime(2099, 1, 1, tzinfo=UTC),
            )
            self.revision = self.event.revision
        answer = self.do(control.ingest(self.engine, self.goal, self.event))
        self.world.seen[f"event {answer['decision']}"] += 1

    @precondition(lambda self: not self.before.grants)
    @rule(everywhere=st.booleans())
    @step
    def grant(self, everywhere):
        for tool in (POST, STAMP):
            self.do(control.grant(self.engine, tool, None if everywhere else self.goal))

    @precondition(lambda self: self.pending())
    @rule(pick=picks, approve=st.booleans())
    @step
    def decide(self, pick, approve):
        pending = self.pending()
        request = pending[pick % len(pending)]["id"]
        self.do(control.decide_approval(self.engine, request, approve))
        try:
            self.do(control.decide_approval(self.engine, request, not approve))
        except ValueError:
            pass
        else:
            raise AssertionError("a decided request took a second decision")
        self.world.seen["approved" if approve else "denied"] += 1

    @precondition(lambda self: self.failed())
    @rule(pick=picks)
    @step
    def retry(self, pick):
        failed = self.failed()
        self.do(store.retry(self.engine, failed[pick % len(failed)]["id"]))

    # Workers

    # One attempt against a held lock is enough for each example; the rest would do nothing.
    @precondition(
        lambda self: len(self.live) < 2 and self.due() and not (self.turned_away and self.locked())
    )
    @rule(server=servers, die_at=deaths(START_STEPS, one_in=6))
    @step
    def start_worker(self, server, die_at):
        locked = self.locked()
        self.turned_away = self.turned_away or locked
        worker = Worker(
            name=f"mote-test-worker-{len(self.workers) + 1}",
            database=self.world.database,
            admin=self.engine,
            tools=self.world.tools,
            directory=self.world.directory,
        )
        self.workers.append(worker)
        self.do(worker.start(server, die_at))
        if saved := self.before.paused.get(worker.job_id):
            worker.pause_id = saved["pause_id"]
        if not worker.dying:
            assert (worker.job_id is not None) == (self.due() and not locked)
        self.settle(worker)
        self.world.seen["second worker turned away"] += locked
        self.world.seen["took over from a lost session"] += len(self.live) == 2

    @precondition(lambda self: self.live)
    @rule(pick=picks, says=turns, server=servers, die_at=deaths(TURN_STEPS, one_in=4))
    @step
    def model_takes_a_turn(self, pick, says, server, die_at):
        worker = self.live[pick % len(self.live)]
        if says == "done":
            self.do(worker.finish(die_at))
        elif says == "error":
            self.do(worker.fail())
        else:
            self.do(worker.ask(self.asks(worker.job_id, says), server, die_at))
        self.settle(worker)
        if says == "done" and worker.has_session and not worker.dying:
            assert worker.result == "completed"

    @precondition(lambda self: self.live and self.breaks < BREAKS)
    @rule(pick=picks, how=st.sampled_from(["session lost", "session lost", "worker dies"]))
    @step
    def worker_breaks(self, pick, how):
        self.breaks += 1
        worker = self.live[pick % len(self.live)]
        if how == "session lost" and worker.has_session:
            self.do(worker.lose_session())
        else:
            self.do(worker.die())
            self.settle(worker)

    # Helpers

    def settle(self, worker):
        self.live = [other for other in self.workers if not other.gone]
        if not worker.gone:
            return
        if worker.dying:
            self.world.seen["worker died"] += 1
            self.world.seen["worker died with a call in doubt"] += any(
                call.in_doubt for call in worker.calls
            )
        else:
            result = worker.result
            if isinstance(result, Exception):
                # A worker without its session cannot save anything, so its run ends in an error.
                # A run that used up its model turns fails too, as it does with a real model.
                expected = (
                    isinstance(result, ModelFailed | MaxTurnsExceeded) or not worker.has_session
                )
                assert expected, f"the run failed with {result!r}"
                result = "failed"
            self.world.seen[f"run ended: {result or 'nothing to do'}"] += 1

    def asks(self, job_id, calls):
        """Give each call a provider call id, or repeat the job's last call under its old id."""
        if calls[0].repeats and self.asked[job_id]:
            return self.asked[job_id][-1:]
        turn = [
            Ask(call.tool, call.text, f"call-{number}")
            for number, call in enumerate(calls, start=len(self.asked[job_id]) + 1)
        ]
        self.asked[job_id] += turn
        return turn

    def jobs(self):
        return self.before.jobs.values()

    def open_jobs(self):
        return sum(job["status"] != "completed" for job in self.jobs())

    def locked(self):
        return any(worker.has_session for worker in self.live)

    def due(self):
        return any(job["status"] in RUNNABLE for job in self.jobs())

    def approvals(self):
        rows = self.before.approvals.values()
        return sorted(rows, key=lambda row: (row["created_at"], row["call_id"]))

    def pending(self):
        return [row for row in self.approvals() if row["decision"] == "pending"]

    def failed(self):
        jobs = sorted(self.jobs(), key=lambda job: job["due_at"])
        return [job for job in jobs if job["status"] == "failed"]

    def drain(self):
        """Let every job run to its end: none may be left stuck.

        A worker that lost its session outlives them all, and then tries one more call.
        """
        if self.locked():
            self.turn_of_the_last_worker("done")
        while any(job["status"] in (*RUNNABLE, "waiting_approval") for job in self.jobs()):
            if self.pending():
                self.decide(pick=0, approve=True)
            else:
                assert self.due(), "a job is left stuck"
                self.start_worker(server="answers", die_at=None)
                if self.locked():
                    self.every_rule_holds()
                    self.turn_of_the_last_worker("done")
            self.every_rule_holds()
        while self.live:
            self.turn_of_the_last_worker([Call(STAMP, "late", repeats=False)])
            if self.live:
                self.worker_breaks(pick=len(self.live) - 1, how="worker dies")
                self.every_rule_holds()

    def turn_of_the_last_worker(self, says):
        last = len(self.live) - 1
        self.model_takes_a_turn(pick=last, says=says, server="answers", die_at=None)
        self.every_rule_holds()

    def teardown(self):
        steps = list(self.steps)
        try:
            if self.before is not None and not self.broken:
                self.drain()
        finally:
            if self.broken:
                self.world.failed = steps
            for worker in self.workers:
                if not worker.gone:
                    self.asyncio.run(worker.die())
            self.asyncio.run(self.engine.dispose())
            self.asyncio.close()


def replay(world: World, steps: list[tuple[str, dict]]) -> JobStates:
    """Run one fixed order of steps, with the same checks as a random one."""
    machine = JobStates(world)
    try:
        for name, arguments in steps:
            getattr(machine, name)(**arguments)
            machine.every_rule_holds()
    finally:
        machine.teardown()
    return machine


def broken_at(error: BaseException) -> tuple:
    """Which check failed, so that a different failure is not taken for the same one."""
    frames = traceback.extract_tb(error.__traceback__)
    return type(error), [frame.lineno for frame in frames if frame.filename == __file__][-1]


def shortest(world: World, steps: list[tuple[str, dict]], error: Exception) -> list:
    """Drop and simplify steps for as long as the same check still fails.

    Hypothesis can shrink too, but it replays whole runs and gives up after five minutes,
    with most of the steps still there. Dropping named steps takes well under a minute.
    """

    def still_fails(candidate):
        try:
            replay(world, candidate)
        except Exception as again:
            return broken_at(again) == broken_at(error)
        return False

    def drop(steps):
        size = len(steps) // 2
        while size:
            kept, before = 1, len(steps)
            while kept < len(steps):
                candidate = steps[:kept] + steps[kept + size :]
                if still_fails(candidate):
                    steps = candidate
                else:
                    kept += size
            if len(steps) == before:
                size //= 2
        return steps

    def simplify(steps):
        for at, (name, arguments) in enumerate(steps):
            simpler = [{"die_at": None}, {"server": "answers"}, {"pick": 0}]
            if isinstance(says := arguments.get("says"), list):
                simpler += [{"says": [call]} for call in says]
            for change in simpler:
                changed = arguments | change
                if changed.keys() == arguments.keys() and changed != arguments:
                    candidate = [*steps[:at], (name, changed), *steps[at + 1 :]]
                    if still_fails(candidate):
                        steps, arguments = candidate, changed
        return steps

    while (shorter := simplify(drop(steps))) != steps:
        steps = shorter
    return steps


@pytest.fixture
def world(database, monkeypatch, tmp_path, caplog):
    install(monkeypatch)
    # A step log is written just before the commit, and these workers can die in between,
    # so it could name a change that never happened.
    monkeypatch.delenv("MOTE_STEP_LOG", raising=False)
    # Dropping a dead worker's sessions makes both log errors that hide the real failure.
    for noisy in ("sqlalchemy.pool", "asyncio"):
        caplog.set_level(logging.CRITICAL, logger=noisy)
    config = tmp_path / "mote.tools.toml"
    config.write_text(TOOLS)
    return World(database, load_registry(config), tmp_path)


@pytest.mark.integration
def test_job_states_hold_in_any_order(world, record_testsuite_property):
    # Every run tries new orders, in CI too.
    options = settings(
        max_examples=EXAMPLES,
        stateful_step_count=STEPS,
        deadline=None,
        derandomize=False,
        database=None,
        phases=(Phase.generate,),
        suppress_health_check=list(HealthCheck),
    )
    try:
        run_state_machine_as_test(lambda: JobStates(world), settings=options)
    except Exception as error:
        if world.failed is None:
            raise
        steps = shortest(world, world.failed, error)
        order = "\n".join(f"    {step!r}," for step in steps)
        broken = str(error).partition("\n")[0]
        raise AssertionError(f"{broken}\nreplay(world, [\n{order}\n])") from error
    for what, count in sorted(world.seen.items()):
        record_testsuite_property(f"job states: {what}", count)


@pytest.mark.integration
def test_the_steps_reach_the_states_they_claim(world):
    """One fixed order, so a random run that passes is known to be able to get this far."""
    post, other_post, stamp = (
        Call(tool, text, repeats=False) for tool, text in ((POST, "a"), (POST, "b"), (STAMP, "a"))
    )

    def start(server="answers"):
        return ("start_worker", {"server": server, "die_at": None})

    def turn(pick, says):
        turn = {"pick": pick, "says": says, "server": "answers", "die_at": None}
        return ("model_takes_a_turn", turn)

    machine = replay(
        world,
        [
            ("a_goal", {"granted": "everywhere"}),
            ("arrives", {"what": "newer event"}),
            ("arrives", {"what": "newer event"}),
            start(),
            ("worker_breaks", {"pick": 0, "how": "session lost"}),
            start(),
            # The worker that lost its session and the one that took over make one call.
            turn(0, [stamp]),
            turn(1, [stamp]),
            turn(1, [post, other_post]),
            ("decide", {"pick": 0, "approve": True}),
            ("decide", {"pick": 0, "approve": False}),
            # The approved call reaches the server, the worker dies, and the next one repeats it.
            start(server="dies"),
            start(),
            turn(1, "done"),
        ],
    )
    reached = {
        "event coalesced",
        "took over from a lost session",
        f"{STAMP} accepted",
        f"{STAMP} duplicate",
        f"{POST} accepted",
        f"{POST} denied_by_operator",
        "worker died with a call in doubt",
        "run ended: waiting_approval",
        "run ended: completed",
    }
    assert reached <= set(+world.seen)
    posts = [call.arguments["text"] for _, call in machine.calls if call.tool == POST]
    assert posts == ["a", "a"]


@pytest.mark.integration
def test_a_run_that_uses_up_its_turns_fails_its_job(world):
    """The runner allows 20 model turns, and a random order can ask for more on one run."""
    stamp = {"says": [Call(STAMP, "a", repeats=False)], "pick": 0, "server": "answers"}
    machine = replay(
        world,
        [
            ("a_goal", {"granted": "everywhere"}),
            ("arrives", {"what": "plain task"}),
            ("start_worker", {"server": "answers", "die_at": None}),
            *[("model_takes_a_turn", stamp | {"die_at": None})] * 20,
        ],
    )
    assert isinstance(machine.workers[0].result, MaxTurnsExceeded)
    assert world.seen["run ended: failed"] == 1
