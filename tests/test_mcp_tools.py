"""MCP tools reach the model only as host proxies, through grants, dedupe and the audit log."""

import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents.sandbox.sandboxes.docker import DockerSandboxClientOptions
from agents.tool_context import ToolContext
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control, runtime
from personal_agent.config import Settings
from personal_agent.store import retry
from personal_agent.tools import ToolConfigError, load_registry
from personal_agent.worker import run_once

SERVER = Path(__file__).resolve().parent / "fake_mcp_server.py"
# A stand-in for a real credential. It must never leave the server process.
TOKEN = "fake-token-abcdef0123456789"
BUILTINS = {"read_goal", "save_brief", "notify"}
UNUSED = "postgresql+asyncpg://unused:unused@localhost/unused"


def write_config(tmp_path, journal, allow=("read_note", "send_note", "archive_note")):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        "[[provider]]\n"
        'id = "core"\n'
        'kind = "builtin"\n'
        'tools = ["read_goal", "save_brief", "notify"]\n'
        "\n[[provider]]\n"
        'id = "notes"\n'
        'kind = "mcp_stdio"\n'
        f"command = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(str(SERVER))}, {json.dumps(str(journal))}]\n"
        'env_from_host = ["MOTE_TEST_TOKEN"]\n'
        f"allow = {json.dumps(list(allow))}\n"
        'default_effect = "none"\n'
        + (
            "\n[provider.tools.send_note]\n"
            'effect = "external"\n'
            'approval = "never"\n'
            'dedupe = "arguments"\n'
            if "send_note" in allow
            else ""
        )
        + (
            '\n[provider.tools.archive_note]\neffect = "external"\napproval = "always"\n'
            if "archive_note" in allow
            else ""
        )
    )
    return path


def journal_entries(journal):
    if not journal.exists():
        return []
    return [json.loads(line) for line in journal.read_text().splitlines()]


def served(journal):
    """The tool calls the fake server actually handled, in order."""
    return [entry["tool"] for entry in journal_entries(journal) if "tool" in entry]


async def goal_and_job(engine):
    goal = await control.create_goal(
        engine, "meeting-1", "Keep the brief current", ["Status", "Owner"]
    )
    event = control.EventInput.model_validate(
        {
            "key": "changed",
            "source": "calendar",
            "resource_id": "meeting-1",
            "revision": 1,
            "starts_at": "2030-01-02T12:00:00+08:00",
        }
    )
    return goal, (await control.ingest(engine, goal, event))["job_id"]


async def call(tools, name, arguments):
    raw = json.dumps(arguments)
    context = ToolContext(
        context=None, tool_name=name, tool_call_id="test-call", tool_arguments=raw
    )
    return await tools[name].on_invoke_tool(context, raw)


def test_a_missing_host_variable_fails_at_startup_without_naming_its_value(tmp_path, monkeypatch):
    monkeypatch.delenv("MOTE_TEST_TOKEN", raising=False)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))
    with pytest.raises(ToolConfigError) as error:
        runtime.SandboxRunner(Settings(UNUSED, tmp_path, "model", "image"), None, tools=registry)
    assert "MOTE_TEST_TOKEN is not set" in str(error.value)


def test_http_providers_still_fail_at_startup(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        '[[provider]]\nid = "github"\nkind = "mcp_http"\nurl = "https://example.test"\n'
        'allow = ["list_issues"]\n'
    )
    settings = Settings(UNUSED, tmp_path, "model", "image", path)
    with pytest.raises(ToolConfigError, match="mcp_http providers are not supported yet"):
        runtime.SandboxRunner(settings, None, tools=load_registry(settings.tools_path))


def test_an_allowed_tool_the_server_does_not_offer_fails_clearly(tmp_path, monkeypatch):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal, allow=("read_note", "invented")))

    async def scenario():
        async with runtime.mcp_tools(registry):
            pass

    with pytest.raises(ToolConfigError, match=r"'notes': the server does not offer \['invented'\]"):
        asyncio.run(scenario())


@pytest.mark.integration
def test_mcp_proxy_tools_are_granted_audited_and_deduplicated(
    database, tmp_path, monkeypatch, caplog
):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    monkeypatch.setenv("MOTE_TEST_UNLISTED", "unlisted-secret-value")
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))
    sent = {"to": "ops", "text": "Maple review brief is ready."}
    schemas = {}

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, job_id = await goal_and_job(engine)
            async with runtime.mcp_tools(registry) as remote:

                async def tools_for(job):
                    built = await runtime.build_tools(registry, engine, job["id"], remote)
                    return {tool.name: tool for tool in built}

                async def first(job):
                    tools = await tools_for(job)
                    # A tool left off `allow` never reaches the model, whatever is offered.
                    assert set(tools) == BUILTINS | {
                        "notes__read_note",
                        "notes__send_note",
                        "notes__archive_note",
                    }
                    schemas.update(
                        {name: tools[name].params_json_schema for name in tools if "__" in name}
                    )
                    # The model-facing schema is the server's own inputSchema.
                    assert set(schemas["notes__read_note"]["properties"]) == {"note_id"}
                    assert set(schemas["notes__send_note"]["properties"]) == {"to", "text"}

                    # An allowed read returns the server's result and is audited.
                    read = await call(tools, "notes__read_note", {"note_id": "17"})
                    assert read["content"][0]["text"] == "note 17: materials pending"

                    # An external tool with no grant never reaches the server.
                    denied = await call(tools, "notes__send_note", sent)
                    assert denied["outcome"] == "denied_permission"
                    assert served(journal) == ["read_note"]

                    # Grants are a trusted operator change, never an agent tool.
                    await control.grant(engine, "notes__send_note", goal)
                    await control.grant(engine, "notes__archive_note", goal)
                    accepted = await call(tools, "notes__send_note", sent)
                    assert accepted["outcome"] == "accepted"
                    text = accepted["result"]["content"][0]["text"]
                    assert text == f"sent to ops: {sent['text']}"

                    # A tool whose config asks for approval pauses the run in the SDK, and
                    # a call that reaches the host without an approval never reaches the server.
                    assert tools["notes__archive_note"].needs_approval is True
                    assert tools["notes__send_note"].needs_approval is False
                    approval = await call(tools, "notes__archive_note", {"note_id": "17"})
                    assert approval["outcome"] == "denied_approval_required"
                    assert "result" not in approval

                    # Different arguments are a different call under dedupe = "arguments".
                    other = await call(tools, "notes__send_note", {**sent, "to": "design"})
                    assert other["outcome"] == "accepted"
                    assert other["effect_id"] != accepted["effect_id"]
                    assert served(journal) == ["read_note", "send_note", "send_note"]
                    raise RuntimeError("simulated worker failure after the external call")

                async def second(job):
                    tools = await tools_for(job)
                    # Rerunning the job returns the stored result without a second call.
                    repeated = await call(tools, "notes__send_note", sent)
                    assert repeated["outcome"] == "duplicate"
                    text = repeated["result"]["content"][0]["text"]
                    assert text == f"sent to ops: {sent['text']}"
                    # A read records no effect, so a rerun deliberately reads again.
                    await call(tools, "notes__read_note", {"note_id": "17"})
                    assert served(journal) == [
                        "read_note",
                        "send_note",
                        "send_note",
                        "read_note",
                    ]
                    return "recovered"

                with pytest.raises(RuntimeError, match="simulated worker failure"):
                    await run_once(engine, first)
                await retry(engine, job_id)
                assert await run_once(engine, second)

            state = await control.inspect_state(engine)
            audited = sorted(
                (attempt["tool"], attempt["outcome"])
                for attempt in state["agent_action_attempts"]
                if attempt["tool"].startswith("notes__")
            )
            assert audited == [
                ("notes__archive_note", "denied_approval_required"),
                ("notes__read_note", "read"),
                ("notes__read_note", "read"),
                ("notes__send_note", "accepted"),
                ("notes__send_note", "accepted"),
                ("notes__send_note", "denied_permission"),
                ("notes__send_note", "duplicate"),
            ]
            effects = [e for e in state["agent_effects"] if e["tool"] == "notes__send_note"]
            assert len(effects) == 2
            stored = next(e for e in effects if e["arguments"] == sent)
            assert stored["result"]["content"][0]["text"] == f"sent to ops: {sent['text']}"
            assert stored["result"]["is_error"] is False
            return state
        finally:
            await engine.dispose()

    state = asyncio.run(scenario())

    # The server process receives the named host variables and nothing else.
    [environment] = [entry for entry in journal_entries(journal) if "environment" in entry]
    assert environment == {"environment": ["MOTE_TEST_TOKEN"], "token_length": len(TOKEN)}
    # No secret value reaches the audit log, the model's tool schemas, or our logs. The
    # sandbox options carry no environment at all, so none can reach the container.
    assert TOKEN not in json.dumps(state, default=str)
    assert TOKEN not in json.dumps(schemas)
    assert TOKEN not in journal.read_text()
    assert TOKEN not in caplog.text
    assert "env" not in DockerSandboxClientOptions.model_fields


def test_tool_images_reach_the_model_as_images_not_text():
    text = {"type": "text", "text": "clicked"}
    image = {"type": "image", "data": "QUJD", "mime_type": "image/png"}
    plain = {"content": [text], "is_error": False}
    assert runtime.show_images(plain) is plain
    denied = {"outcome": "denied_permission", "effect_id": None}
    assert runtime.show_images(denied) is denied
    for reply, wrap in (
        ({"content": [text, image]}, lambda result: result),
        (
            {"outcome": "accepted", "effect_id": "e", "result": {"content": [text, image]}},
            lambda result: {"outcome": "accepted", "effect_id": "e", "result": result},
        ),
    ):
        said, seen = runtime.show_images(reply)
        assert json.loads(said.text) == wrap({"content": [text]})
        assert seen.image_url == "data:image/png;base64,QUJD"


@pytest.mark.integration
def test_the_runner_connects_the_servers_for_one_job_and_closes_them(
    database, tmp_path, monkeypatch
):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))
    sandbox = MagicMock()
    sandbox.__aenter__ = AsyncMock(return_value=sandbox)
    sandbox.__aexit__ = AsyncMock(return_value=False)
    client = SimpleNamespace(create=AsyncMock(return_value=sandbox))
    monkeypatch.setattr(runtime, "from_env", MagicMock())
    monkeypatch.setattr(runtime, "DockerSandboxClient", lambda docker: client)
    monkeypatch.setattr(runtime, "save_state", lambda path, state: None)
    offered = []

    async def run(agent, prompt, *, session, run_config, max_turns):
        offered.extend(tool.name for tool in agent.tools)
        return SimpleNamespace(final_output="Done", interruptions=[])

    monkeypatch.setattr(runtime.Runner, "run", run)

    async def scenario():
        engine = create_async_engine(database)
        try:
            _, job_id = await goal_and_job(engine)
            runner = runtime.SandboxRunner(
                Settings(database, tmp_path, "configured-model", "python:3.12-slim"),
                engine,
                tools=registry,
            )
            assert await runner({"id": job_id, "prompt": "Check the notes"}) == "Done"
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    assert set(offered) == BUILTINS | {
        "notes__read_note",
        "notes__send_note",
        "notes__archive_note",
    }
    # The server started for this job and was closed with it; the model called nothing.
    assert [entry for entry in journal_entries(journal) if "environment" in entry]
    assert served(journal) == []


@pytest.mark.integration
def test_a_proxy_tool_failure_is_audited_and_records_no_effect(database, tmp_path, monkeypatch):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))
    spec = next(s for s in registry.specs if s.name == "notes__send_note")

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "notes__send_note", goal)

            async def runner(job):
                async def broken(arguments):
                    raise TimeoutError("the server stopped answering")

                result = await control.invoke_tool(
                    engine, job["id"], spec, {"to": "ops", "text": "ready"}, executor=broken
                )
                assert result["outcome"] == "failed_tool_error"
                assert result["result"]["error"].startswith("TimeoutError")
                return "done"

            assert await run_once(engine, runner)
            state = await control.inspect_state(engine)
            assert state["agent_effects"] == []
            [attempt] = state["agent_action_attempts"]
            assert attempt["outcome"] == "failed_tool_error" and attempt["effect_id"] is None
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_malformed_proxy_arguments_are_audited_and_reach_no_server(database, tmp_path, monkeypatch):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))
    spec = next(s for s in registry.specs if s.name == "notes__send_note")
    client = SimpleNamespace(call_tool=AsyncMock())
    remote = runtime.RemoteTool(client=client, name="send_note", description="", schema={})

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "notes__send_note", goal)

            async def runner(job):
                tool = runtime.proxy_tool(engine, job["id"], spec, remote)
                for raw in ("{not json", "[1, 2]"):
                    context = ToolContext(
                        context=None, tool_name=spec.name, tool_call_id="bad", tool_arguments=raw
                    )
                    reply = await tool.on_invoke_tool(context, raw)
                    assert reply == {"outcome": "denied_invalid_arguments"}
                return "done"

            assert await run_once(engine, runner)
            client.call_tool.assert_not_called()
            state = await control.inspect_state(engine)
            assert state["agent_effects"] == []
            assert sorted(
                (row["outcome"], row["arguments"]["raw"]) for row in state["agent_action_attempts"]
            ) == [
                ("denied_invalid_arguments", "[1, 2]"),
                ("denied_invalid_arguments", "{not json"),
            ]
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_an_error_result_records_no_effect_so_a_retry_calls_again(database, tmp_path, monkeypatch):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))
    spec = next(s for s in registry.specs if s.name == "notes__send_note")
    answers = [
        {"content": [{"type": "text", "text": "busy"}], "is_error": True},
        {"content": [{"type": "text", "text": "sent"}]},
    ]

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "notes__send_note", goal)

            async def server(arguments):
                return answers.pop(0)

            async def runner(job):
                arguments = {"to": "ops", "text": "ready"}
                first = await control.invoke_tool(
                    engine, job["id"], spec, arguments, executor=server
                )
                assert first["outcome"] == "failed_tool_error"
                assert first["result"]["is_error"] is True
                second = await control.invoke_tool(
                    engine, job["id"], spec, arguments, executor=server
                )
                assert second["outcome"] == "accepted"
                return "done"

            assert await run_once(engine, runner)
            assert answers == []
            state = await control.inspect_state(engine)
            assert len(state["agent_effects"]) == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())
