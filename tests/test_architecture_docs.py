"""Keep the diagram's public event tools and durable records aligned with Mote."""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock

from personal_agent import control, runtime, store


def test_architecture_diagram_matches_event_contract(monkeypatch):
    guide = Path(__file__).resolve().parents[1] / "docs/architecture/README.md"
    diagram = guide.read_text().split("```mermaid", 1)[1].split("```", 1)[0]
    monkeypatch.setattr(control, "read_goal", AsyncMock(return_value={"revision": 1}))
    tools = asyncio.run(runtime.event_tools(None, "example-job"))
    names = diagram.split('Tools["', 1)[1].split('"]', 1)[0].split(", ")
    assert sorted(names) == sorted(tool.name for tool in tools)
    for table in (store.jobs, control.goals, control.effects, control.attempts):
        assert f'[("{table.name}")]' in diagram, f"Update architecture diagram for {table.name}"
