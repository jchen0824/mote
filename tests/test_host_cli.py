"""Host CLI tools run allow-listed commands, checked and audited like every other tool."""

import asyncio
import json
import logging
import re
import sys
import time
from pathlib import Path

import pytest
from agents.tool_context import ToolContext
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import control, runtime
from personal_agent.config import Settings
from personal_agent.tools import HostCommand, ToolConfigError, denied_argument, load_registry
from personal_agent.worker import run_once

SCRIPT = Path(__file__).resolve().parent / "fake_host_cli.py"
# A stand-in for a real credential. It must never leave the CLI process.
TOKEN = "fake-token-abcdef0123456789"
UNUSED = "postgresql+asyncpg://unused:unused@localhost/unused"
SHELL_ARGUMENT = "--text=; rm -rf x $(echo hi) | && `id`"


def command(allow_args=(".*",), timeout_s=10.0, max_output_bytes=4096):
    return HostCommand(
        provider="notes",
        argv=("/bin/echo",),
        allow_args=tuple(re.compile(pattern) for pattern in allow_args),
        timeout_s=timeout_s,
        max_output_bytes=max_output_bytes,
        env_from_host=(),
    )


def write_config(tmp_path, journal):
    """Providers over one fake CLI; the fixed argv prefix picks its behaviour."""
    path = tmp_path / "mote.tools.toml"

    def provider(name, mode, allow_args, extra=""):
        argv = [sys.executable, str(SCRIPT), str(journal), mode]
        return (
            "[[provider]]\n"
            f'id = "{name}"\n'
            'kind = "host_cli"\n'
            f"argv = {json.dumps(argv)}\n"
            f"allow_args = {json.dumps(allow_args)}\n"
            'effect = "external"\n'
            'approval = "never"\n'
            f"{extra}"
        )

    path.write_text(
        '[[provider]]\nid = "core"\nkind = "builtin"\ntools = ["read_goal"]\n\n'
        + provider(
            "notes",
            "echo",
            ["--text=.*", "--note=[0-9]+"],
            'env_from_host = ["MOTE_TEST_TOKEN"]\ntimeout_s = 10\nmax_output_bytes = 4096\n',
        )
        + "\n"
        + provider("slow", "sleep", [], "timeout_s = 0.5\nmax_output_bytes = 4096\n")
        + "\n"
        + provider("loud", "flood", [], "timeout_s = 10\nmax_output_bytes = 1024\n")
        + "\n"
        + provider("broken", "fail", [], "timeout_s = 10\nmax_output_bytes = 4096\n")
        + "\n"
        + provider("records", "nul", [], "timeout_s = 10\nmax_output_bytes = 4096\n")
    )
    return path


def runs(journal):
    """Every run the fake CLI actually started, in order."""
    if not journal.exists():
        return []
    return [json.loads(line) for line in journal.read_text().splitlines()]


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


def tools_for(registry, engine, job_id):
    async def build():
        return {tool.name: tool for tool in await runtime.build_tools(registry, engine, job_id)}

    return build()


@pytest.mark.parametrize(
    ("allow_args", "arguments", "expected"),
    [
        pytest.param((r"--since=\d+",), {"args": ["--since=7"]}, None, id="allowed"),
        pytest.param((r"--since=\d+", "-v"), {"args": ["-v"]}, None, id="second-pattern"),
        pytest.param((".*",), {"args": []}, None, id="no-arguments"),
        pytest.param((), {"args": []}, None, id="no-patterns-no-arguments"),
        pytest.param(
            (), {"args": ["-v"]}, "denied_argument_not_allowed", id="no-patterns-rejects-arguments"
        ),
        pytest.param(
            (r"--since=\d+",),
            {"args": ["--since=7; rm -rf /"]},
            "denied_argument_not_allowed",
            id="prefix-match-is-not-enough",
        ),
        pytest.param(
            (r"\d+",), {"args": ["x7"]}, "denied_argument_not_allowed", id="suffix-match-too"
        ),
        pytest.param(
            ("[a-z]+",),
            {"args": ["ok", "--root"]},
            "denied_argument_not_allowed",
            id="one-bad-argument-denies-the-call",
        ),
        pytest.param((".*",), {"args": "ok"}, "denied_invalid_arguments", id="args-not-a-list"),
        pytest.param((".*",), {"args": [7]}, "denied_invalid_arguments", id="argument-not-text"),
        pytest.param((".*",), {}, "denied_invalid_arguments", id="no-args-key"),
        pytest.param(
            (".*",),
            {"args": [], "nonce": 1},
            "denied_invalid_arguments",
            id="spare-key-cannot-vary-the-idempotency-key",
        ),
    ],
)
def test_allow_args_checks_every_argument_over_its_whole_length(allow_args, arguments, expected):
    assert denied_argument(command(allow_args), arguments) == expected


def test_an_unusable_allow_args_pattern_fails_at_startup(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        '[[provider]]\nid = "shell"\nkind = "host_cli"\nargv = ["git"]\n'
        'allow_args = ["log(\\\\d"]\ntimeout_s = 1\nmax_output_bytes = 1024\n'
    )
    with pytest.raises(ToolConfigError, match=r"'shell': allow_args 'log\(\\\\d' is no regex"):
        load_registry(path)


def test_a_host_cli_provider_is_registered_as_a_command_the_host_can_run(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        '[[provider]]\nid = "shell"\nkind = "host_cli"\nargv = ["git", "log"]\n'
        'allow_args = ["--since=.*"]\ntimeout_s = 5\nmax_output_bytes = 2048\n'
        'env_from_host = ["GIT_CONFIG_GLOBAL"]\neffect = "external"\napproval = "never"\n'
    )
    registry = load_registry(path)
    [registered] = registry.commands
    assert registered.provider == "shell"
    assert registered.argv == ("git", "log")
    assert [pattern.pattern for pattern in registered.allow_args] == ["--since=.*"]
    assert (registered.timeout_s, registered.max_output_bytes) == (5.0, 2048)
    assert [spec.name for spec in registry.specs] == ["shell"]


def test_a_missing_host_variable_fails_at_startup_without_naming_its_value(tmp_path, monkeypatch):
    monkeypatch.delenv("MOTE_TEST_TOKEN", raising=False)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))
    with pytest.raises(ToolConfigError) as error:
        runtime.SandboxRunner(Settings(UNUSED, tmp_path, "model", "image"), None, tools=registry)
    assert "MOTE_TEST_TOKEN is not set" in str(error.value)


def test_the_model_sees_the_program_its_allow_list_and_one_argument_list(tmp_path, monkeypatch):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))
    spec = next(spec for spec in registry.specs if spec.name == "notes")
    runnable = next(item for item in registry.commands if item.provider == "notes")
    tool = runtime.host_cli_tool(None, "example-job", spec, runnable)
    assert tool.params_json_schema == runtime.CLI_SCHEMA
    assert tool.strict_json_schema
    assert "--text=.*, --note=[0-9]+" in tool.description
    assert "No shell runs" in tool.description
    assert TOKEN not in tool.description


@pytest.mark.integration
def test_an_argument_outside_the_allow_list_is_denied_before_any_process_starts(
    database, tmp_path, monkeypatch
):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "notes", goal)

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                denied = await call(tools, "notes", {"args": ["--text=fine", "--root"]})
                assert denied["outcome"] == "denied_argument_not_allowed"
                assert "result" not in denied
                return "done"

            assert await run_once(engine, runner)
            # The program never ran, so it recorded nothing at all.
            assert runs(journal) == []
            state = await control.inspect_state(engine)
            assert state["agent_effects"] == []
            [attempt] = state["agent_action_attempts"]
            assert attempt["outcome"] == "denied_argument_not_allowed"
            assert attempt["effect_id"] is None
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_shell_characters_reach_the_program_literally(database, tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    monkeypatch.setenv("MOTE_TEST_UNLISTED", "unlisted-secret-value")
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, job_id = await goal_and_job(engine)
            await control.grant(engine, "notes", goal)

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                accepted = await call(tools, "notes", {"args": [SHELL_ARGUMENT, "--note=17"]})
                assert accepted["outcome"] == "accepted"
                result = accepted["result"]
                assert result["exit_code"] == 0
                assert result["truncated"] is False
                # The program echoes what it received: one argument, not a parsed command.
                assert json.loads(result["stdout"]) == [SHELL_ARGUMENT, "--note=17"]
                # Rerunning the same job answers from the stored result, running nothing.
                repeated = await call(tools, "notes", {"args": [SHELL_ARGUMENT, "--note=17"]})
                assert repeated["outcome"] == "duplicate"
                assert repeated["result"]["stdout"] == result["stdout"]
                return "done"

            assert await run_once(engine, runner)
            [started] = runs(journal)
            assert started["args"] == [SHELL_ARGUMENT, "--note=17"]
            # The process receives PATH and the named variable, and nothing else of the
            # host: not HOME, not the unlisted secret. Python itself adds LC_CTYPE once
            # it is running, which is the child's own doing rather than an inherited one.
            assert set(started["environment"]) - {"LC_CTYPE"} == {"MOTE_TEST_TOKEN", "PATH"}
            return await control.inspect_state(engine)
        finally:
            await engine.dispose()

    state = asyncio.run(scenario())
    [effect] = state["agent_effects"]
    assert effect["tool"] == "notes" and effect["result"]["exit_code"] == 0
    # No secret value reaches the audit log, the journal, or our logs.
    assert TOKEN not in json.dumps(state, default=str)
    assert TOKEN not in journal.read_text()
    assert TOKEN not in caplog.text


@pytest.mark.integration
def test_a_command_over_its_timeout_is_killed_and_recorded_as_timeout(
    database, tmp_path, monkeypatch
):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "slow", goal)

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                stopped = await call(tools, "slow", {"args": []})
                assert stopped["outcome"] == "timeout"
                assert stopped["result"] == {"error": "the command was killed after 0.5s"}
                return "done"

            assert await run_once(engine, runner)
            state = await control.inspect_state(engine)
            # No effect row, so a retry of the job may run the command again.
            assert state["agent_effects"] == []
            [attempt] = state["agent_action_attempts"]
            assert (attempt["outcome"], attempt["effect_id"]) == ("timeout", None)
            # The program started and never reached its own finish line.
            assert [entry["mode"] for entry in runs(journal)] == ["sleep"]
        finally:
            await engine.dispose()

    started = time.monotonic()
    asyncio.run(scenario())
    # The 30 second sleep was killed at the timeout rather than waited out.
    assert time.monotonic() - started < 20


@pytest.mark.integration
def test_output_over_the_cap_is_cut_and_marked(database, tmp_path, monkeypatch):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "loud", goal)

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                accepted = await call(tools, "loud", {"args": []})
                assert accepted["outcome"] == "accepted"
                result = accepted["result"]
                # Each stream is capped on its own, and the cut is reported.
                assert result["stdout"] == "o" * 1024
                assert result["stderr"] == "e" * 1024
                assert result["truncated"] is True
                assert result["exit_code"] == 0
                return "done"

            assert await run_once(engine, runner)
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_nul_bytes_in_output_are_replaced_so_the_result_can_be_stored(
    database, tmp_path, monkeypatch
):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "records", goal)

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                accepted = await call(tools, "records", {"args": []})
                # PostgreSQL's JSONB refuses NUL; storing it would roll back the audit.
                assert accepted["outcome"] == "accepted"
                assert accepted["result"]["stdout"] == "first\ufffdsecond\ufffd"
                assert accepted["result"]["stderr"] == "warn\ufffd"
                again = await call(tools, "records", {"args": []})
                assert again["outcome"] == "duplicate"
                assert again["result"] == accepted["result"]
                return "done"

            assert await run_once(engine, runner)
            # The stored result answered the repeat, so the program ran once.
            assert len(runs(journal)) == 1
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_a_non_zero_exit_is_the_programs_answer_and_still_records_its_effect(
    database, tmp_path, monkeypatch
):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    registry = load_registry(write_config(tmp_path, tmp_path / "journal.jsonl"))

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal, _ = await goal_and_job(engine)
            await control.grant(engine, "broken", goal)

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                accepted = await call(tools, "broken", {"args": []})
                assert accepted["outcome"] == "accepted"
                assert accepted["result"]["exit_code"] == 3
                assert accepted["result"]["stderr"].strip() == "the note is already archived"
                return "done"

            assert await run_once(engine, runner)
            state = await control.inspect_state(engine)
            [effect] = state["agent_effects"]
            assert effect["result"]["exit_code"] == 3
        finally:
            await engine.dispose()

    asyncio.run(scenario())


@pytest.mark.integration
def test_a_call_with_no_grant_never_starts_the_program(database, tmp_path, monkeypatch):
    monkeypatch.setenv("MOTE_TEST_TOKEN", TOKEN)
    journal = tmp_path / "journal.jsonl"
    registry = load_registry(write_config(tmp_path, journal))

    async def scenario():
        engine = create_async_engine(database)
        try:
            await goal_and_job(engine)

            async def runner(job):
                tools = await tools_for(registry, engine, job["id"])
                denied = await call(tools, "notes", {"args": ["--note=17"]})
                assert denied["outcome"] == "denied_permission"
                return "done"

            assert await run_once(engine, runner)
            assert runs(journal) == []
        finally:
            await engine.dispose()

    asyncio.run(scenario())


def test_a_timeout_kills_the_programs_that_the_command_started(tmp_path):
    journal = tmp_path / "journal.jsonl"
    spawner = HostCommand(
        provider="notes",
        argv=(sys.executable, str(SCRIPT), str(journal), "spawn"),
        allow_args=(),
        timeout_s=0.5,
        max_output_bytes=4096,
        env_from_host=(),
    )
    started = time.monotonic()
    with pytest.raises(control.ToolTimeout):
        asyncio.run(runtime.run_command(spawner, {"args": []}))
    # The descendant held the pipes open, yet the call ended at its timeout.
    assert time.monotonic() - started < 5
    [child] = [int(entry["args"][0]) for entry in runs(journal) if entry["mode"] == "spawned"]
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        if not alive(child):
            break
        time.sleep(0.05)
    else:
        pytest.fail("the command's child outlived the timeout")


def alive(pid):
    """A killed process that nobody has reaped yet is a zombie, and counts as dead."""
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except FileNotFoundError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def test_a_host_cli_cannot_take_a_built_in_tools_name(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        "[[provider]]\n"
        'id = "notify"\n'
        'kind = "host_cli"\n'
        'argv = ["/bin/echo"]\n'
        "timeout_s = 1\n"
        "max_output_bytes = 100\n"
    )
    with pytest.raises(ToolConfigError, match="reserved for a built-in tool"):
        load_registry(path)
