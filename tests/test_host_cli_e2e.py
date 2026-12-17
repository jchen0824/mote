"""End to end: a host CLI tool through the CLI commands, the worker and the Docker sandbox.

Only the model is scripted, so CI makes no paid call. Everything else is what an
operator runs: `init`, `goal`, `grant`, `event`, `work`, `activity`, a `MOTE_TOOLS`
config, the sandboxed agent run, `control.invoke_tool` and a real process on the host.
"""

import json
import os
import sys
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext
from docker import from_env

from personal_agent import cli, runtime

SCRIPT = Path(__file__).with_name("fake_host_cli.py")


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
def test_a_host_cli_tool_runs_end_to_end_through_the_worker(
    database, tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    journal = tmp_path / "journal.jsonl"
    config = tmp_path / "mote.tools.toml"
    argv = [sys.executable, str(SCRIPT), str(journal), "echo"]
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
        'approval = "never"\n'
        'dedupe = "arguments"\n'
    )
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setenv("AGENT_DATA_DIR", str(workspace))
    monkeypatch.setenv("SANDBOX_IMAGE", "python:3.12-slim")
    monkeypatch.setenv("MOTE_TOOLS", str(config))
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["personal-agent", *args])
        cli.main()
        return capsys.readouterr().out.strip()

    answers = {}

    async def respond(agent, *_args, **_kwargs):
        # The scripted model: the tools are the ones the runner built for this job.
        tools = {tool.name: tool for tool in agent.tools}
        assert {"read_goal", "save_brief", "stamp"} <= set(tools)

        async def invoke(name, arguments):
            raw = json.dumps(arguments)
            context = ToolContext(
                context=None, tool_name=name, tool_call_id=f"test-{name}", tool_arguments=raw
            )
            return await tools[name].on_invoke_tool(context, raw)

        answers["first"] = await invoke("stamp", {"args": ["meeting-1"]})
        answers["repeat"] = await invoke("stamp", {"args": ["meeting-1"]})
        answers["shell"] = await invoke("stamp", {"args": ["$(whoami)"]})
        stamped = answers["first"]["result"]["stdout"].strip()
        await invoke("save_brief", {"text": f"Status\n{stamped}"})
        return SimpleNamespace(final_output="Stamped and saved the brief.", interruptions=[])

    monkeypatch.setattr(runtime.Runner, "run", respond)

    assert command("init") == "Database initialized"
    goal_id = command("goal", "meeting-1", "Keep the brief current", "--heading", "Status")
    command("grant", "stamp", "--goal", goal_id)
    payload = tmp_path / "calendar.json"
    payload.write_text(
        json.dumps(
            {
                "key": "meeting-1-1",
                "source": "calendar",
                "resource_id": "meeting-1",
                "revision": 1,
                "starts_at": "2030-01-02T04:00:00+00:00",
            }
        )
    )
    try:
        decision = json.loads(command("event", goal_id, str(payload)))
        assert decision["decision"] == "enqueued"
        assert command("work", "--once") == "Task completed"
        assert command("work", "--once") == "No task available"

        assert answers["first"]["outcome"] == "accepted"
        assert answers["first"]["result"] == {
            "exit_code": 0,
            "stdout": '["meeting-1"]\n',
            "stderr": "",
            "truncated": False,
        }
        # The repeat answers from the stored effect, and the shell text never runs.
        assert answers["repeat"]["outcome"] == "duplicate"
        assert answers["repeat"]["result"] == answers["first"]["result"]
        assert answers["shell"]["outcome"] == "denied_argument_not_allowed"
        runs = [json.loads(line) for line in journal.read_text().splitlines()]
        assert [run["args"] for run in runs] == [["meeting-1"]]

        jobs = json.loads(command("jobs"))
        assert [(job["status"], job["attempts"]) for job in jobs] == [("completed", 1)]
        activity = json.loads(command("activity"))
        stamps = [e for e in activity["agent_effects"] if e["tool"] == "stamp"]
        assert len(stamps) == 1
        assert stamps[0]["arguments"] == {"args": ["meeting-1"]}
        assert stamps[0]["result"] == answers["first"]["result"]
        attempts = [a for a in activity["agent_action_attempts"] if a["tool"] == "stamp"]
        assert sorted(a["outcome"] for a in attempts) == [
            "accepted",
            "denied_argument_not_allowed",
            "duplicate",
        ]
        accepted = next(a for a in attempts if a["outcome"] == "accepted")
        assert accepted["effect_id"] == stamps[0]["id"]
        briefs = [e for e in activity["agent_effects"] if e["tool"] == "save_brief"]
        assert [brief["arguments"]["text"] for brief in briefs] == ['Status\n["meeting-1"]']
    finally:
        with closing(from_env()) as docker:
            for container in docker.containers.list(
                all=True, filters={"label": f"personal-agent.workspace={workspace}"}
            ):
                container.remove(force=True)
