import json
import os
import sys
from contextlib import closing
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from agents.tool_context import ToolContext
from docker import from_env

from personal_agent import cli, control, runtime

SLOTS = {
    1: "2030-01-02T04:00:00+00:00",
    2: "2030-01-02T05:00:00+00:00",
}


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
def test_calendar_reschedule_updates_the_brief_and_local_outbox(
    database, tmp_path, monkeypatch, capsys
):
    workspace = tmp_path / "workspace"
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setenv("AGENT_DATA_DIR", str(workspace))
    monkeypatch.setenv("SANDBOX_IMAGE", "python:3.12-slim")
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["personal-agent", *args])
        cli.main()
        return capsys.readouterr().out.strip()

    invoke_tool = control.invoke_tool

    async def daytime_call(engine, job_id, spec, arguments, *, now=None, **options):
        # Drive the notification path even when CI runs during Singapore quiet hours.
        return await invoke_tool(
            engine,
            job_id,
            spec,
            arguments,
            now=now or datetime(2030, 1, 1, 2, tzinfo=UTC),
            **options,
        )

    async def respond(agent, *_args, **_kwargs):
        tools = {tool.name: tool for tool in agent.tools}

        async def invoke(name, arguments):
            raw = json.dumps(arguments)
            context = ToolContext(
                context=None, tool_name=name, tool_call_id=f"test-{name}", tool_arguments=raw
            )
            return await tools[name].on_invoke_tool(context, raw)

        goal = await invoke("read_goal", {})
        await invoke("save_brief", {"text": f"Status\nMeeting starts at {goal['starts_at']}."})
        await invoke("notify", {"text": "Meeting brief ready."})
        return SimpleNamespace(final_output="Prepared the meeting brief.", interruptions=[])

    monkeypatch.setattr(control, "invoke_tool", daytime_call)
    monkeypatch.setattr(runtime.Runner, "run", respond)

    assert command("init") == "Database initialized"
    goal_id = command(
        "goal", "meeting-1", "Keep the brief current", "--heading", "Status", "--notify"
    )
    job_ids = {}
    payload = tmp_path / "calendar.json"
    try:
        for revision, starts_at in SLOTS.items():
            payload.write_text(
                json.dumps(
                    {
                        "key": f"meeting-1-{revision}",
                        "source": "calendar",
                        "resource_id": "meeting-1",
                        "revision": revision,
                        "starts_at": starts_at,
                    }
                )
            )
            decision = json.loads(command("event", goal_id, str(payload)))
            assert decision["decision"] == "enqueued"
            job_ids[revision] = decision["job_id"]
            assert command("work", "--once") == "Task completed"

        assert command("work", "--once") == "No task available"
        jobs = json.loads(command("jobs"))
        assert len(jobs) == 2
        assert {job["id"] for job in jobs} == set(job_ids.values())
        assert all(job["status"] == "completed" and job["attempts"] == 1 for job in jobs)
        activity = json.loads(command("activity"))
        assert [(goal["id"], goal["revision"]) for goal in activity["agent_goals"]] == [
            (goal_id, 2)
        ]
        assert [grant["tool"] for grant in activity["agent_grants"]] == ["notify"]
        effects = activity["agent_effects"]
        assert len(effects) == 4
        assert {
            (
                effect["goal_id"],
                effect["revision"],
                effect["job_id"],
                effect["tool"],
                effect["arguments"]["text"],
                effect["idempotency_key"],
            )
            for effect in effects
        } == {
            (goal_id, revision, job_id, tool, text, f"{goal_id}:{revision}:{tool}")
            for revision, job_id in job_ids.items()
            for tool, text in (
                ("save_brief", f"Status\nMeeting starts at {SLOTS[revision]}."),
                ("notify", "Meeting brief ready."),
            )
        }
        attempts = activity["agent_action_attempts"]
        # Each job audits its read_goal call as well as its two accepted effects.
        assert len(attempts) == 6
        assert {
            (a["job_id"], a["tool"], a["outcome"], a["effect_id"])
            for a in attempts
            if a["tool"] != "read_goal"
        } == {(effect["job_id"], effect["tool"], "accepted", effect["id"]) for effect in effects}
        assert sorted(a["job_id"] for a in attempts if a["tool"] == "read_goal") == sorted(
            job_ids.values()
        )
    finally:
        with closing(from_env()) as docker:
            for container in docker.containers.list(
                all=True, filters={"label": f"personal-agent.workspace={workspace}"}
            ):
                container.remove(force=True)
