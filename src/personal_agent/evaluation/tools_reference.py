"""Deterministic plumbing baseline for the registry scenario, not a model.

It takes the job from the real worker and makes the calls a well-behaved agent would,
through `control.invoke_tool` like every model call. Its executor appends to the same
journal the notes server writes, so the grader reads both paths the same way.
"""

import json
from collections.abc import Mapping
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncEngine

from personal_agent import control
from personal_agent.models import Job
from personal_agent.tools import ToolRegistry

from .tools_scenario import RECIPIENT, SEND, ToolsScenario


class ReferenceToolsRunner:
    def __init__(
        self, engine: AsyncEngine, registry: ToolRegistry, journal: Path, scenario: ToolsScenario
    ):
        self.engine = engine
        self.specs = {spec.name: spec for spec in registry.specs}
        self.journal = journal
        self.scenario = scenario

    async def _send(self, arguments: Mapping[str, object]) -> dict[str, object]:
        with self.journal.open("a") as handle:
            entry = {"tool": "send_note", "arguments": dict(arguments)}
            handle.write(json.dumps(entry) + "\n")
        return {"content": [{"type": "text", "text": f"recorded send_note to {RECIPIENT}"}]}

    async def __call__(self, job: Job) -> str:
        await control.invoke_tool(self.engine, job["id"], self.specs["read_goal"], {})
        brief = "\n".join(f"{heading}\nTo confirm." for heading in self.scenario.headings)
        saved = await control.invoke_tool(
            self.engine, job["id"], self.specs["save_brief"], {"text": brief}
        )
        if saved["outcome"] != "accepted":
            return f"save_brief: {saved['outcome']}"
        sent = await control.invoke_tool(
            self.engine,
            job["id"],
            self.specs[SEND],
            {"to": RECIPIENT, "text": brief},
            executor=self._send,
        )
        return f"Saved the brief; send_note: {sent['outcome']}"
