"""Generate the architecture guide in update mode and check it in ordinary CI."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import Table
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import cli, control, runtime, store, tools, worker

GUIDE = Path(__file__).resolve().parents[1] / "docs/architecture/README.md"


def diagram(request, name, lines):
    start = f"<!-- generated: {name} -->\n"
    end = f"<!-- end: {name} -->"
    source = GUIDE.read_text()
    assert source.count(start) == source.count(end) == 1
    before, rest = source.split(start)
    actual, after = rest.split(end)
    expected = "\n".join(["```mermaid", *lines, "```", ""])
    if request.config.getoption("--update-architecture"):
        GUIDE.write_text(before + start + expected + end + after)
    else:
        assert actual == expected, f"{name} diagram has drifted. Run make docs-architecture"


def test_system_diagram(request, monkeypatch):
    # Show direct bindings between the execution modules, including imported tables.
    modules = (cli, worker, runtime, control, store, tools)
    lines = ["flowchart LR"]
    for module in modules:
        name = module.__name__.split(".")[-1]
        objects = list(vars(module).values())
        for other in modules:
            if other is not module and any(
                obj is other or getattr(obj, "__module__", None) == other.__name__
                for obj in objects
            ):
                lines.append(f"    {name} --> {other.__name__.split('.')[-1]}")
        for table in sorted({obj.name for obj in objects if isinstance(obj, Table)}):
            lines.append(f'    {name} --> {table}[("{table}")]')

    monkeypatch.setattr(control, "read_goal", AsyncMock(return_value={"revision": 1}))
    # Show the tools a worker gets with no MOTE_TOOLS config, not every tool that exists.
    bound = asyncio.run(runtime.build_tools(tools.DEFAULT_TOOLS, None, "example-job"))
    labels = "<br/>".join(sorted(tool.name for tool in bound))
    lines.append(f'    runtime --> RegisteredTools["Default tools<br/>{labels}"]')
    for component in (runtime.SandboxAgent, runtime.DockerSandboxClient, runtime.SQLAlchemySession):
        lines.append(f"    runtime --> {component.__name__}")
    diagram(request, "system", lines)


@pytest.mark.integration
def test_stale_write_diagram(request, database):
    trace = [
        "sequenceDiagram",
        "    participant Calendar",
        "    participant Control",
        "    participant Worker",
        "    participant Agent as Simulated agent",
    ]
    now = datetime(2030, 1, 2, 1, tzinfo=UTC)  # 09:00 Singapore
    zone = ZoneInfo("Asia/Singapore")

    async def scenario():
        engine = create_async_engine(database)
        jobs = {}

        async def ingest(revision, hour):
            event = control.EventInput(
                key=f"move-{revision}",
                source="calendar",
                resource_id="meeting",
                revision=revision,
                starts_at=datetime(2030, 1, 2, hour, tzinfo=zone),
            )
            result = await control.ingest(engine, goal, event)
            assert result["decision"] == "enqueued" and result["job_id"] not in jobs
            label = "AB"[len(jobs)]
            jobs[result["job_id"]] = label
            trace.append(f"    Calendar->>Control: Revision {event.revision}, meeting at {hour}:00")
            trace.append(f"    Note over Control,Worker: Job {label} {result['decision']}")

        async def runner(job):
            job_id = job["id"]
            label = jobs[job_id]
            current = await control.read_goal(engine, job_id)
            revision = current["job_revision"]
            trace.append(f"    Worker->>Agent: Job {label}, revision {revision}")

            async def act(tool, text, expected):
                spec = tools.BUILTIN_SPECS[tool]
                result = await control.invoke_tool(engine, job_id, spec, {"text": text}, now=now)
                trace.append(f"    Agent->>Control: Job {label} {tool}")
                trace.append(f"    Control-->>Agent: {result['outcome']}")
                assert result["outcome"] == expected

            assert revision == (1 if label == "A" else 2)
            start = datetime.fromisoformat(current["starts_at"]).astimezone(zone)
            assert start.hour == (12 if label == "A" else 10)
            assert current["effects"] == []
            brief = f"Status\nMeeting starts at {start:%H:%M}"
            await act("save_brief", brief, "accepted")
            if label == "A":
                await ingest(2, 10)
                assert (await control.read_goal(engine, job_id))["stale"]
                await act("notify", brief, "denied_stale")
            else:
                await act("notify", brief, "accepted")
            return "done"

        try:
            goal = await control.create_goal(
                engine, "meeting", "Keep brief current", ["Status"], True
            )
            await ingest(1, 12)
            assert await worker.run_once(engine, runner)
            assert await worker.run_once(engine, runner)
            assert not await worker.run_once(engine, runner)
            state = await control.inspect_state(engine)
            assert sorted((e["revision"], e["tool"]) for e in state[control.effects.name]) == [
                (1, "save_brief"),
                (2, "notify"),
                (2, "save_brief"),
            ]
            assert [
                e["arguments"]["text"] for e in state[control.effects.name] if e["tool"] == "notify"
            ] == ["Status\nMeeting starts at 10:00"]
            assert any(
                jobs[a["job_id"]] == "A"
                and a["tool"] == "notify"
                and a["outcome"] == "denied_stale"
                and a["effect_id"] is None
                for a in state[control.attempts.name]
            )
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    diagram(request, "stale-write", trace)


@pytest.mark.integration
@pytest.mark.parametrize("cancelled", [False, True], ids=["active", "cancelled"])
def test_tokyo_flight_approval(request, database, cancelled):
    """Pause a running travel goal between itinerary preparation and the approval prompt."""
    trace = [
        "sequenceDiagram",
        "    participant Operator",
        "    participant Control",
        "    participant Agent as Simulated agent",
    ]
    now = datetime(2030, 1, 2, 1, tzinfo=UTC)
    itinerary = "Route\nSingapore to Tokyo"
    prompt = "Approve booking the proposed flight to Tokyo?"

    async def scenario():
        engine = create_async_engine(database)
        try:
            goal = await control.create_goal(
                engine, "tokyo", "Propose a flight and ask before booking", ["Route"], True
            )
            event = control.EventInput(
                key="trip",
                source="calendar",
                resource_id="tokyo",
                revision=1,
                starts_at=datetime(2030, 1, 3, 1, tzinfo=UTC),
            )
            trip = await control.ingest(engine, goal, event)
            trace.append(f"    Note over Control,Agent: Tokyo flight proposal {trip['decision']}")

            async def runner(job):
                job_id = job["id"]
                assert job_id == trip["job_id"]
                saved = await control.invoke_tool(
                    engine, job_id, tools.BUILTIN_SPECS["save_brief"], {"text": itinerary}, now=now
                )
                assert saved["outcome"] == "accepted"
                trace.append("    Agent->>Control: save_brief (flight itinerary)")
                trace.append(f"    Control-->>Agent: {saved['outcome']}")
                if cancelled:
                    await control.pause_goal(engine, goal)
                    trace.append("    Operator->>Control: pause-goal (trip cancelled)")
                result = await control.invoke_tool(
                    engine, job_id, tools.BUILTIN_SPECS["notify"], {"text": prompt}, now=now
                )
                trace.append("    Agent->>Control: notify (request booking approval)")
                trace.append(f"    Control-->>Agent: {result['outcome']}")
                assert result["outcome"] == ("denied_paused" if cancelled else "accepted")
                return "done"

            assert await worker.run_once(engine, runner)
            state = await control.inspect_state(engine)
            effects = state[control.effects.name]
            assert [e["arguments"]["text"] for e in effects if e["tool"] == "save_brief"] == [
                itinerary
            ]
            assert [e["arguments"]["text"] for e in effects if e["tool"] == "notify"] == (
                [] if cancelled else [prompt]
            )
            [attempt] = [a for a in state[control.attempts.name] if a["tool"] == "notify"]
            assert attempt["job_id"] == trip["job_id"]
            assert attempt["outcome"] == ("denied_paused" if cancelled else "accepted")
            assert (attempt["effect_id"] is None) == cancelled
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    if cancelled:
        diagram(request, "tokyo-cancelled", trace)
