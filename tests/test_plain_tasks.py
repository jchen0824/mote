"""Plain tasks, jobs enqueued with no goal, call registry tools under install-wide grants."""

import asyncio
import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tool_context import ToolContext
from sqlalchemy import insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control, runtime
from personal_agent.config import Settings
from personal_agent.store import enqueue, jobs, list_jobs, retry
from personal_agent.tools import BUILTIN_SPECS, load_registry
from personal_agent.worker import run_once

SCRIPT = Path(__file__).resolve().parent / "fake_host_cli.py"


def write_config(tmp_path: Path, journal: Path) -> Path:
    """Built-in tools beside two host CLIs over the fake program: one external, one read."""
    path = tmp_path / "mote.tools.toml"

    def provider(name: str, extra: str) -> str:
        argv = [sys.executable, str(SCRIPT), str(journal), "echo"]
        return (
            f'[[provider]]\nid = "{name}"\nkind = "host_cli"\nargv = {json.dumps(argv)}\n'
            'allow_args = ["--text=.*"]\ntimeout_s = 10\nmax_output_bytes = 4096\n' + extra
        )

    path.write_text(
        '[[provider]]\nid = "event"\nkind = "builtin"\n'
        'tools = ["read_goal", "save_brief", "notify"]\n\n'
        + provider("notes", 'effect = "external"\napproval = "never"\n')
        + "\n"
        + provider("lookup", 'effect = "none"\n')
    )
    return path


def runs(journal: Path) -> list[dict[str, object]]:
    if not journal.exists():
        return []
    return [json.loads(line) for line in journal.read_text().splitlines()]


async def call(tools, name, arguments):
    raw = json.dumps(arguments)
    context = ToolContext(
        context=None, tool_name=name, tool_call_id="test-call", tool_arguments=raw
    )
    return await tools[name].on_invoke_tool(context, raw)


async def tools_for(registry, engine, job_id):
    return {tool.name: tool for tool in await runtime.build_tools(registry, engine, job_id)}


async def other_goal(engine) -> str:
    return await control.create_goal(engine, "meeting-1", "Keep the brief current", ["Status"])


@pytest.mark.integration
def test_a_plain_task_calls_a_globally_granted_tool_audited_against_its_job(database, tmp_path):
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            await control.grant(engine, "notes", None)
            job_id = await enqueue(engine, "Write a note", datetime.now(UTC), "plain")

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                # The built-ins read and write goal state, so a plain task never sees them.
                assert set(tools) == {"notes", "lookup"}
                accepted = await call(tools, "notes", {"args": ["--text=hello"]})
                assert accepted["outcome"] == "accepted"
                assert json.loads(accepted["result"]["stdout"]) == ["--text=hello"]
                # A read needs no grant by default, and is audited without an effect.
                looked = await call(tools, "lookup", {"args": ["--text=find"]})
                assert json.loads(looked["stdout"]) == ["--text=find"]
                return "done"

            assert await run_once(engine, runner) == "completed"
            state = await control.inspect_state(engine)
            [effect] = state["agent_effects"]
            assert (effect["job_id"], effect["tool"]) == (job_id, "notes")
            assert (effect["goal_id"], effect["revision"]) == (None, None)
            assert effect["idempotency_key"].startswith(f"job:{job_id}:notes:")
            assert sorted((a["tool"], a["outcome"]) for a in state["agent_action_attempts"]) == [
                ("lookup", "read"),
                ("notes", "accepted"),
            ]
            assert all(a["job_id"] == job_id for a in state["agent_action_attempts"])
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    assert [entry["args"] for entry in runs(journal)] == [["--text=hello"], ["--text=find"]]


@pytest.mark.integration
def test_a_plain_task_is_denied_a_tool_granted_only_to_goals(database, tmp_path):
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            await control.grant(engine, "notes", await other_goal(engine))
            await enqueue(engine, "Write a note", datetime.now(UTC), "plain")

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                denied = await call(tools, "notes", {"args": ["--text=hello"]})
                assert denied["outcome"] == "denied_permission"
                # A built-in reached by hand is refused too: it needs a goal binding.
                notified = await control.invoke_tool(
                    engine, job["id"], BUILTIN_SPECS["notify"], {"text": "hello"}
                )
                assert notified["outcome"] == "denied_unbound_job"
                return "done"

            assert await run_once(engine, runner) == "completed"
            state = await control.inspect_state(engine)
            assert state["agent_effects"] == []
            assert sorted(a["outcome"] for a in state["agent_action_attempts"]) == [
                "denied_permission",
                "denied_unbound_job",
            ]
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    # The program never started.
    assert runs(journal) == []


@pytest.mark.integration
def test_a_retried_plain_task_does_not_repeat_a_call_it_already_made(database, tmp_path):
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            await control.grant(engine, "notes", None)
            job_id = await enqueue(engine, "Write a note", datetime.now(UTC), "plain")
            answers = []

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                answers.append(await call(tools, "notes", {"args": ["--text=hello"]}))
                if len(answers) == 1:
                    raise RuntimeError("the worker lost the model after the call")
                return "done"

            with pytest.raises(RuntimeError):
                await run_once(engine, runner)
            await retry(engine, job_id)
            assert await run_once(engine, runner) == "completed"
            first, second = answers
            assert first["outcome"] == "accepted"
            assert second["outcome"] == "duplicate"
            assert second["effect_id"] == first["effect_id"]
            assert second["result"] == first["result"]
            [job] = await list_jobs(engine)
            assert job["attempts"] == 2
            assert len((await control.inspect_state(engine))["agent_effects"]) == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    assert len(runs(journal)) == 1


@pytest.mark.integration
def test_plain_tasks_keep_their_effects_apart_and_respect_job_state(database, tmp_path):
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))
    notes = next(spec for spec in registry.specs if spec.name == "notes")
    command = next(item for item in registry.commands if item.provider == "notes")

    async def execute(arguments):
        return await runtime.run_command(command, arguments)

    async def scenario():
        engine = create_async_engine(database)
        try:
            await control.grant(engine, "notes", None)
            first = await enqueue(engine, "First", datetime.now(UTC), "first")
            await enqueue(engine, "Second", datetime(2100, 1, 1, tzinfo=UTC), "second")
            arguments = {"args": ["--text=same"]}
            # A queued job is not running, so it may not act yet.
            queued = await control.invoke_tool(engine, first, notes, arguments, executor=execute)
            assert queued["outcome"] == "denied_inactive_job"

            async def runner(job):
                answer = await control.invoke_tool(
                    engine, job["id"], notes, arguments, executor=execute
                )
                assert answer["outcome"] == "accepted"
                # An approval rule still applies to a plain task.
                guarded = await control.invoke_tool(
                    engine, job["id"], replace(notes, approval="always"), arguments
                )
                assert guarded["outcome"] == "denied_approval_required"
                return "done"

            assert await run_once(engine, runner) == "completed"
            [second] = [j["id"] for j in await list_jobs(engine) if j["id"] != first]
            async with engine.begin() as connection:
                await connection.execute(
                    jobs.update().where(jobs.c.id == second).values(due_at=datetime.now(UTC))
                )
            # The same arguments in another job are another effect: keys are per job.
            assert await run_once(engine, runner) == "completed"
            effects = (await control.inspect_state(engine))["agent_effects"]
            assert sorted(e["job_id"] for e in effects) == sorted([first, second])
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    assert len(runs(journal)) == 2


@pytest.mark.integration
def test_an_effect_has_both_goal_and_revision_or_neither(database):
    async def scenario():
        engine = create_async_engine(database)
        try:
            goal = await other_goal(engine)
            job_id = await enqueue(engine, "Write a note", datetime.now(UTC), "plain")
            with pytest.raises(IntegrityError, match="agent_effects_goal_revision_check"):
                async with engine.begin() as connection:
                    await connection.execute(
                        insert(control.effects).values(
                            id="half",
                            goal_id=goal,
                            revision=None,
                            tool="notes",
                            job_id=job_id,
                            arguments={},
                            idempotency_key="half",
                        )
                    )
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
@pytest.mark.parametrize("approve", [True, False])
def test_a_plain_task_pauses_for_the_operator_like_any_other_job(
    database, tmp_path, monkeypatch, approve
):
    """An approval tool pauses an enqueued job, and the operator's decision resolves it."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    # Memory consolidation calls the model API when the sandbox closes; fail it fast.
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")
    journal = tmp_path / "journal.jsonl"
    config = write_config(tmp_path, journal)
    config.write_text(config.read_text().replace('approval = "never"', 'approval = "always"'))
    registry = load_registry(config)
    arguments = {"args": ["--text=hello"]}
    scripts = [
        ScriptedModel([[function_call("notes", arguments, call_id="call_1")]]),
        ScriptedModel([[assistant_message("Noted." if approve else "Left it.")]]),
    ]
    sandbox_agent = runtime.SandboxAgent

    def scripted_agent(**options):
        return sandbox_agent(**{**options, "model": scripts.pop(0)})

    monkeypatch.setattr(runtime, "SandboxAgent", scripted_agent)
    settings = Settings(database, tmp_path / "workspace", "test-model", "python:3.12-slim")

    async def run_in_fresh_worker():
        engine = create_async_engine(database)
        try:
            return await run_once(engine, runtime.SandboxRunner(settings, engine, tools=registry))
        finally:
            await engine.dispose()

    async def scenario():
        engine = create_async_engine(database)
        try:
            await control.grant(engine, "notes", None)
            job_id = await enqueue(engine, "Write a note", datetime.now(UTC), "plain")
            assert await run_in_fresh_worker() == "waiting_approval"
            # The pause comes before the call, so nothing has run on the host yet.
            assert runs(journal) == []
            [request] = await control.list_approvals(engine)
            assert (request["job_id"], request["tool"]) == (job_id, "notes")
            assert request["arguments"] == arguments
            await control.decide_approval(engine, request["id"], approve)
            assert await run_in_fresh_worker() == "completed"
            [job] = await list_jobs(engine)
            assert job["result"] == ("Noted." if approve else "Left it.")
            state = await control.inspect_state(engine)
            notes = [a for a in state["agent_action_attempts"] if a["tool"] == "notes"]
            if approve:
                assert len(runs(journal)) == 1
                [effect] = state["agent_effects"]
                assert (effect["job_id"], effect["goal_id"], effect["revision"]) == (
                    job_id,
                    None,
                    None,
                )
                assert effect["idempotency_key"].startswith(f"job:{job_id}:notes:")
                assert [a["outcome"] for a in notes] == ["accepted"]
            else:
                assert runs(journal) == []
                assert state["agent_effects"] == []
                assert [a["outcome"] for a in notes] == ["denied_by_operator"]
            assert not scripts
        finally:
            await engine.dispose()

    asyncio.run(scenario())
