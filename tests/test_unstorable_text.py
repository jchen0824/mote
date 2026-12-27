"""PostgreSQL refuses NUL and lone surrogates. Neither may lose a record or stop the queue."""

import asyncio
import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path

import pytest
from agents.tool_context import ToolContext
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control, runtime
from personal_agent.models import Paused, PendingCall
from personal_agent.store import enqueue, list_jobs, record_answer, retry, storable_json
from personal_agent.tools import load_registry
from personal_agent.worker import run_once

SERVER = Path(__file__).resolve().parent / "fake_mcp_server.py"
TOOL = "notes__send_raw"
# A NUL, and half of an emoji's surrogate pair, as a model or a tool could send them.
UNSTORABLE = ["\x00", "\ud83d"]


def send_raw_registry(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        '[[provider]]\nid = "notes"\nkind = "mcp_stdio"\n'
        f"command = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(str(SERVER))}, {json.dumps(str(tmp_path / 'journal.jsonl'))}]\n"
        'allow = ["send_raw"]\n\n[provider.tools.send_raw]\n'
        'effect = "external"\napproval = "never"\ndedupe = "arguments"\n'
    )
    return load_registry(path)


def sent(tmp_path):
    entries = (tmp_path / "journal.jsonl").read_text().splitlines()
    return [entry["arguments"] for entry in map(json.loads, entries) if "tool" in entry]


async def call(tools, raw):
    [tool] = [tool for tool in tools if tool.name == TOOL]
    context = ToolContext(context=None, tool_name=TOOL, tool_call_id="call_1", tool_arguments=raw)
    return await tool.on_invoke_tool(context, raw)


def test_only_unstorable_parts_of_a_json_value_change():
    value = {"a\x00": ["b\ud83d", {"c": float("nan")}, float("inf")]}
    assert storable_json(value) == {"a\ufffd": ["b\ufffd", {"c": None}, None]}
    ordinary = {"text": "tab\t, 😀 and \u0001", "n": [1, 2.5, True, None]}
    assert storable_json(ordinary) == ordinary


@pytest.mark.integration
def test_a_tool_that_answers_with_nul_is_recorded_and_not_called_again(database, tmp_path):
    registry = send_raw_registry(tmp_path)

    async def scenario():
        engine = create_async_engine(database)
        try:
            job_id = await enqueue(engine, "Send the note", datetime.now(UTC), "note")
            await control.grant(engine, TOOL, None)
            replies = []

            async def runner(job):
                async with runtime.mcp_tools(registry) as remote:
                    tools = await runtime.build_tools(registry, engine, job["id"], remote)
                    replies.append(await call(tools, json.dumps({"text": "ready"})))
                if len(replies) == 1:
                    raise RuntimeError("the worker failed after the call")
                return "done"

            with pytest.raises(RuntimeError, match="after the call"):
                await run_once(engine, runner)
            await retry(engine, job_id)
            assert await run_once(engine, runner) == "completed"

            assert sent(tmp_path) == [{"text": "ready"}]
            assert [reply["outcome"] for reply in replies] == ["accepted", "duplicate"]
            assert replies[0]["result"]["content"][0]["text"] == "sent\ufffdready"
            state = await control.inspect_state(engine)
            assert len(state["agent_effects"]) == 1
            assert len(state["agent_action_attempts"]) == 2
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("early", [False, True], ids=["after-memory", "before-memory"])
@pytest.mark.parametrize("bad", UNSTORABLE)
def test_an_answer_that_cannot_be_stored_does_not_stop_the_queue(database, bad, early):
    async def scenario():
        engine = create_async_engine(database)
        try:
            await enqueue(engine, "First", datetime.now(UTC), "first")
            await enqueue(engine, "Second", datetime.now(UTC), "second")

            async def runner(job):
                answer = f"{job['prompt']}{bad}"
                if early:
                    await record_answer(engine, job, answer)
                return answer

            assert await run_once(engine, runner) == "completed"
            assert await run_once(engine, runner) == "completed"
            finished = [(job["result"], job["attempts"]) for job in await list_jobs(engine)]
            assert finished == [("First\ufffd", 1), ("Second\ufffd", 1)]
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.parametrize("bad", UNSTORABLE)
def test_the_operator_approves_the_arguments_that_run(database, tmp_path, bad):
    registry = send_raw_registry(tmp_path)
    registry = replace(
        registry, specs=tuple(replace(spec, approval="always") for spec in registry.specs)
    )
    arguments = {"text": f"ready{bad}"}
    shown = {"text": "ready\ufffd"}

    async def scenario():
        engine = create_async_engine(database)
        try:
            await enqueue(engine, "Send the note", datetime.now(UTC), "note")
            await control.grant(engine, TOOL, None)

            async def pause(job):
                pending = PendingCall(call_id="call_1", tool=TOOL, arguments=arguments)
                return Paused(state="saved-run-state", calls=(pending,))

            assert await run_once(engine, pause) == "waiting_approval"
            [request] = await control.list_approvals(engine)
            assert request["arguments"] == shown
            await control.decide_approval(engine, request["id"], approve=True)

            async def resume(job):
                async with runtime.mcp_tools(registry) as remote:
                    tools = await runtime.build_tools(
                        registry, engine, job["id"], remote, approved={"call_1": request["id"]}
                    )
                    reply = await call(tools, json.dumps(arguments))
                assert reply["outcome"] == "accepted"
                return "done"

            assert await run_once(engine, resume) == "completed"
            assert sent(tmp_path) == [shown]
            [effect] = (await control.inspect_state(engine))["agent_effects"]
            assert effect["arguments"] == shown
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_malformed_arguments_with_nul_are_audited(database, tmp_path):
    registry = send_raw_registry(tmp_path)

    async def scenario():
        engine = create_async_engine(database)
        try:
            await enqueue(engine, "Send the note", datetime.now(UTC), "note")

            async def runner(job):
                async with runtime.mcp_tools(registry) as remote:
                    tools = await runtime.build_tools(registry, engine, job["id"], remote)
                    reply = await call(tools, '{"text": "\x00')
                assert reply == {"outcome": "denied_invalid_arguments"}
                return "done"

            assert await run_once(engine, runner) == "completed"
            [attempt] = (await control.inspect_state(engine))["agent_action_attempts"]
            assert attempt["arguments"] == {"raw": '{"text": "\ufffd'}
        finally:
            await engine.dispose()

    asyncio.run(scenario())
