import asyncio
import json
import os
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agents.testing import ScriptedModel, assistant_message, function_call
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control, runtime
from personal_agent.config import Settings
from personal_agent.models import Paused, PendingCall
from personal_agent.store import list_jobs
from personal_agent.tools import BUILTIN_SPECS, DEFAULT_TOOLS, ToolRegistry, load_registry
from personal_agent.worker import run_once

FAKE_CLI = Path(__file__).resolve().parent / "fake_host_cli.py"
BRIEF = "Status\nMaterials pending.\nOwner\nNot specified."

SAVE_BRIEF = replace(BUILTIN_SPECS["save_brief"], approval="always")
GUARDED = ToolRegistry(
    tuple(SAVE_BRIEF if spec.name == "save_brief" else spec for spec in DEFAULT_TOOLS.specs)
)


def paused(*calls: tuple[str, str]) -> Paused:
    return Paused(
        state="saved-run-state",
        calls=tuple(
            PendingCall(call_id=call_id, tool="save_brief", arguments={"text": text})
            for call_id, text in calls
        ),
    )


async def setup(engine):
    goal = await control.create_goal(
        engine, "meeting-1", "Keep the brief current", ["Status", "Owner"]
    )
    event = control.EventInput(
        key="changed",
        source="calendar",
        resource_id="meeting-1",
        revision=1,
        starts_at=datetime(2030, 1, 2, 4, tzinfo=UTC),
    )
    return (await control.ingest(engine, goal, event))["job_id"]


async def status(engine, job_id):
    return next(job["status"] for job in await list_jobs(engine) if job["id"] == job_id)


@pytest.mark.integration
def test_approval_binds_to_job_tool_and_arguments(database):
    async def scenario():
        engine = create_async_engine(database)
        try:
            job_id = await setup(engine)

            async def pause(job):
                return paused(("call_1", BRIEF))

            assert await run_once(engine, pause) == "waiting_approval"
            assert await status(engine, job_id) == "waiting_approval"
            assert await run_once(engine, pause) is None
            [request] = await control.list_approvals(engine)
            assert (request["job_id"], request["tool"], request["arguments"]) == (
                job_id,
                "save_brief",
                {"text": BRIEF},
            )
            decided = await control.decide_approval(engine, request["id"], approve=True)
            assert decided["job_status"] == "queued"
            with pytest.raises(ValueError, match="not waiting"):
                await control.decide_approval(engine, request["id"], approve=False)

            async def resume(job):
                changed = await control.invoke_tool(
                    engine, job["id"], SAVE_BRIEF, {"text": BRIEF + "\nChanged"}
                )
                assert changed["outcome"] == "denied_approval_required"
                approved = await control.invoke_tool(engine, job["id"], SAVE_BRIEF, {"text": BRIEF})
                assert approved["outcome"] == "accepted"
                return "saved"

            assert await run_once(engine, resume) == "completed"
            assert await control.list_approvals(engine) == []
            state = await control.inspect_state(engine)
            assert [e["arguments"] for e in state["agent_effects"]] == [{"text": BRIEF}]
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_job_waits_for_every_decision_and_records_denials(database):
    async def scenario():
        engine = create_async_engine(database)
        try:
            job_id = await setup(engine)

            async def pause(job):
                return paused(("call_1", "first"), ("call_2", "second"))

            assert await run_once(engine, pause) == "waiting_approval"
            first, second = await control.list_approvals(engine)
            assert (await control.decide_approval(engine, first["id"], approve=False))[
                "job_status"
            ] == "waiting_approval"
            assert await run_once(engine, pause) is None
            assert (await control.decide_approval(engine, second["id"], approve=True))[
                "job_status"
            ] == "queued"
            attempts = (await control.inspect_state(engine))["agent_action_attempts"]
            assert [(a["tool"], a["arguments"], a["outcome"]) for a in attempts] == [
                ("save_brief", {"text": "first"}, "denied_by_operator")
            ]
            newer = control.EventInput(
                key="moved",
                source="calendar",
                resource_id="meeting-1",
                revision=2,
                starts_at=datetime(2030, 1, 2, 5, tzinfo=UTC),
            )
            goal = (await control.inspect_state(engine))["agent_goals"][0]["id"]
            woken = await control.ingest(engine, goal, newer)
            assert woken["decision"] == "enqueued" and woken["job_id"] != job_id
            assert (await control.read_goal(engine, job_id))["job_revision"] == 1
            with pytest.raises(ValueError, match="Unknown approval"):
                await control.decide_approval(engine, "missing", approve=True)
            assert await status(engine, job_id) == "queued"
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
@pytest.mark.parametrize("approve", [True, False])
def test_paused_sandbox_run_resumes_after_worker_restart(database, tmp_path, monkeypatch, approve):
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    # Memory consolidation calls the model API when the sandbox closes; fail it fast.
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")
    scripts = [
        ScriptedModel([[function_call("save_brief", {"text": BRIEF}, call_id="call_1")]]),
        ScriptedModel([[assistant_message("Brief saved." if approve else "Left it unsaved.")]]),
    ]
    sandbox_agent = runtime.SandboxAgent

    def scripted_agent(**options):
        return sandbox_agent(**{**options, "model": scripts.pop(0)})

    monkeypatch.setattr(runtime, "SandboxAgent", scripted_agent)
    settings = Settings(database, tmp_path / "workspace", "test-model", "python:3.12-slim")

    async def run_in_fresh_worker():
        engine = create_async_engine(database)
        try:
            return await run_once(engine, runtime.SandboxRunner(settings, engine, tools=GUARDED))
        finally:
            await engine.dispose()

    async def scenario():
        engine = create_async_engine(database)
        try:
            job_id = await setup(engine)
            assert await run_in_fresh_worker() == "waiting_approval"
            assert (await control.inspect_state(engine))["agent_effects"] == []
            [request] = await control.list_approvals(engine)
            assert (request["tool"], request["arguments"]) == ("save_brief", {"text": BRIEF})
            await control.decide_approval(engine, request["id"], approve)
            assert await run_in_fresh_worker() == "completed"
            [job] = await list_jobs(engine)
            assert job["result"] == ("Brief saved." if approve else "Left it unsaved.")
            state = await control.inspect_state(engine)
            outcomes = [a["outcome"] for a in state["agent_action_attempts"]]
            if approve:
                assert [e["arguments"] for e in state["agent_effects"]] == [{"text": BRIEF}]
                assert outcomes == ["accepted"]
            else:
                assert state["agent_effects"] == []
                assert outcomes == ["denied_by_operator"]
            assert job["id"] == job_id and not scripts
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
@pytest.mark.parametrize("approve", [True, False])
def test_a_host_cli_tool_waits_for_the_operator_before_it_runs(
    database, tmp_path, monkeypatch, approve
):
    """A host-run tool pauses like a built-in one, and runs only after an approval."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    # Memory consolidation calls the model API when the sandbox closes; fail it fast.
    monkeypatch.setenv("OPENAI_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("OPENAI_AGENTS_DISABLE_TRACING", "1")
    journal = tmp_path / "journal.jsonl"
    config = tmp_path / "mote.tools.toml"
    argv = [sys.executable, str(FAKE_CLI), str(journal), "echo"]
    config.write_text(
        '[[provider]]\nid = "core"\nkind = "builtin"\ntools = ["read_goal", "save_brief"]\n\n'
        "[[provider]]\n"
        'id = "stamp"\n'
        'kind = "host_cli"\n'
        f"argv = {json.dumps(argv)}\n"
        'allow_args = ["[A-Za-z0-9-]{1,40}"]\n'
        "timeout_s = 10\n"
        "max_output_bytes = 4096\n"
        'effect = "external"\n'
        'approval = "always"\n'
        'dedupe = "arguments"\n'
    )
    registry = load_registry(config)
    scripts = [
        ScriptedModel([[function_call("stamp", {"args": ["meeting-1"]}, call_id="call_1")]]),
        ScriptedModel([[assistant_message("Stamped." if approve else "Left it unstamped.")]]),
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

    def runs():
        return journal.read_text().splitlines() if journal.exists() else []

    async def scenario():
        engine = create_async_engine(database)
        try:
            await setup(engine)
            goal = (await control.inspect_state(engine))["agent_goals"][0]["id"]
            await control.grant(engine, "stamp", goal)
            assert await run_in_fresh_worker() == "waiting_approval"
            # The pause comes before the call, so nothing has run on the host yet.
            assert runs() == []
            [request] = await control.list_approvals(engine)
            assert (request["tool"], request["arguments"]) == ("stamp", {"args": ["meeting-1"]})
            await control.decide_approval(engine, request["id"], approve)
            assert await run_in_fresh_worker() == "completed"
            [job] = await list_jobs(engine)
            assert job["result"] == ("Stamped." if approve else "Left it unstamped.")
            state = await control.inspect_state(engine)
            stamps = [a for a in state["agent_action_attempts"] if a["tool"] == "stamp"]
            if approve:
                assert len(runs()) == 1
                [effect] = [e for e in state["agent_effects"] if e["tool"] == "stamp"]
                assert effect["result"]["stdout"] == '["meeting-1"]\n'
                assert [a["outcome"] for a in stamps] == ["accepted"]
            else:
                assert runs() == []
                assert state["agent_effects"] == []
                assert [a["outcome"] for a in stamps] == ["denied_by_operator"]
            assert not scripts
        finally:
            await engine.dispose()

    asyncio.run(scenario())
