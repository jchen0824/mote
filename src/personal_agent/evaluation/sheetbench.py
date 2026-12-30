"""Run HUD's stock agent and Mote on the same HUD browser task, for a paired comparison.

Import this after `configure_local_hud`, because it imports HUD. HUD starts the task and
grades it; nothing here computes, reads or forwards an expected answer.
"""

import asyncio
import json
import os
import re
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any, ClassVar, Literal, cast

from agents import (
    Model,
    ModelResponse,
    OpenAIChatCompletionsModel,
    OpenAIResponsesModel,
    TResponseInputItem,
)
from agents.exceptions import MaxTurnsExceeded
from hud import Run
from hud.agents.base import Agent
from hud.agents.openai.agent import OpenAIAgent
from hud.agents.openai.tools.mcp_proxy import OpenAIMCPProxyTool
from hud.agents.openai_compatible.agent import OpenAIChatAgent
from hud.agents.openai_compatible.tools.mcp_proxy import OpenAICompatibleMCPProxyTool
from hud.agents.types import AgentConfig, AgentStep
from hud.capabilities.mcp import MCPClient
from hud.types import Step
from openai import AsyncOpenAI

from personal_agent.metering import SpendingCapReached, Tokens, UsageMeter
from personal_agent.tools import ToolRegistry, load_registry

from .browser_bridge import TOKEN_ENV

# "mote-unchecked" is Mote without its instruction to check its own result.
Arm = Literal["hud", "mote", "mote-unchecked"]
ARMS: dict[str, tuple[Arm, ...]] = {
    "both": ("hud", "mote"),
    "hud": ("hud",),
    "mote": ("mote",),
    "self-check": ("mote-unchecked", "mote"),
}
# Does Mote's work on one prompt with these tools and returns its final answer.
Work = Callable[[str, ToolRegistry], Awaitable[str]]


class Metered:
    """Counts and caps the calls of one of HUD's stock agents, and times its run."""

    def __init__(self, config: Any, meter: UsageMeter):
        super().__init__(config)  # type: ignore[call-arg]
        self.meter = meter
        self.seconds = 0.0

    async def __call__(self, run: Run) -> None:
        started = time.monotonic()
        try:
            await super().__call__(run)  # type: ignore[misc]
        finally:
            self.seconds = time.monotonic() - started

    async def get_response(self, *args: Any, **kwargs: Any) -> AgentStep:
        self.meter.authorize("task")
        tokens = None
        try:
            step: AgentStep = await super().get_response(*args, **kwargs)  # type: ignore[misc]
            if step.usage is not None:
                tokens = Tokens(
                    input=step.usage.prompt_tokens or 0,
                    cached_input=step.usage.cached_tokens or 0,
                    output=step.usage.completion_tokens or 0,
                )
            return step
        finally:
            self.meter.record("task", tokens)


# Both stock agents keep only the MCP tools, so an environment that also offers a shell does
# not give this arm something Mote's arm lacks.
class StockAgent(Metered, OpenAIChatAgent):  # type: ignore[misc, unused-ignore]
    """HUD's own chat-completions loop, unchanged except that its calls are metered."""

    tool_catalog: ClassVar[tuple[Any, ...]] = (OpenAICompatibleMCPProxyTool,)


class StockResponsesAgent(Metered, OpenAIAgent):  # type: ignore[misc, unused-ignore]
    """HUD's own loop for OpenAI models, over the Responses API, metered the same way."""

    tool_catalog: ClassVar[tuple[Any, ...]] = (OpenAIMCPProxyTool,)


class MoteAgent(Agent[AgentConfig]):  # type: ignore[misc, unused-ignore]
    """Hand the task prompt and HUD's browser tools to Mote, then let HUD grade the sheet."""

    def __init__(self, config: AgentConfig, work: Work, directory: Path):
        super().__init__(config)
        self.work = work
        self.directory = directory
        self.seconds = 0.0

    async def __call__(self, run: Run) -> None:
        started = time.monotonic()
        try:
            registry = await browser_registry(run, self.directory / "mote.tools.toml")
            run.trace.content = await self.work(run.prompt_text, registry)
            run.trace.stop_reason = "done"
        except MaxTurnsExceeded:
            # HUD's loop also ends normally at its turn limit, and the sheet is still graded.
            run.trace.stop_reason = "max_steps"
        except SpendingCapReached as error:
            run.trace.status = "error"
            run.record(Step(source="system", error=str(error)))
            return
        finally:
            self.seconds = time.monotonic() - started
        run.trace.status = "completed"


async def browser_registry(run: Run, path: Path) -> ToolRegistry:
    """Allow-list every tool of the run's MCP capabilities in a Mote tool config."""
    manifest = run.client.manifest
    found = [c for c in manifest.bindings if c.protocol == MCPClient.protocol] if manifest else []
    if not found:
        raise ValueError("The HUD environment offers no MCP tools, which both arms need")
    lines = []
    for capability in found:
        # The bound address goes through HUD's control channel; the manifest's does not.
        bound = run.client.binding(capability.name)
        client = cast(MCPClient, await run.client.open(capability.name))
        names = [tool.name for tool in await client.list_tools()]
        arguments = [
            "-m",
            "personal_agent.evaluation.browser_bridge",
            bound.url,
            bound.params.get("transport") or "streamable-http",
        ]
        token = bound.params.get("auth_token")
        if token:
            if len(found) > 1:
                raise ValueError("More than one MCP capability needs a token; only one can")
            os.environ[TOKEN_ENV] = token
        # A JSON string is also a TOML string. The effect stays "none" although clicks do
        # change the sheet: any other effect makes Mote answer a repeated click or key press
        # from its records, and the grader reads the sheet, not Mote's effect rows.
        lines += [
            "[[provider]]",
            f"id = {json.dumps(re.sub(r'[^A-Za-z0-9_-]', '_', capability.name))}",
            'kind = "mcp_stdio"',
            f"command = {json.dumps(sys.executable)}",
            f"args = {json.dumps(arguments)}",
            f"env_from_host = {json.dumps([TOKEN_ENV] if token else [])}",
            f"allow = {json.dumps(names)}",
            'default_effect = "none"',
            "",
        ]
    await asyncio.to_thread(path.write_text, "\n".join(lines))
    return load_registry(path)


def images_as_user_messages(items: list[TResponseInputItem]) -> list[TResponseInputItem]:
    """Move tool images into a user message, as HUD's stock chat agent does.

    Chat Completions has no images in tool results, so the SDK would drop them and Mote
    would not see the browser. A run of tool results stays unbroken: its image follows it.
    """
    result: list[Any] = []
    waiting: list[Any] = []

    def flush() -> None:
        if waiting:
            text = {"type": "input_text", "text": "Tool returned the following:"}
            result.extend({"role": "user", "content": [text, image]} for image in waiting)
            waiting.clear()

    for item in items:
        entry: Any = item
        output = entry.get("output") if entry.get("type") == "function_call_output" else None
        if output is None:
            flush()
        elif isinstance(output, list):
            images = [part for part in output if part.get("type") == "input_image"]
            texts = [part for part in output if part.get("type") != "input_image"]
            entry = {**entry, "output": texts}
            # HUD's agent also keeps only a result's last image.
            waiting.extend(images[-1:])
        result.append(entry)
    flush()
    return result


class SeeingChatModel(OpenAIChatCompletionsModel):
    """The SDK's chat-completions model, with tool images the model can see."""

    async def get_response(
        self,
        system_instructions: str | None,
        input: str | list[TResponseInputItem],
        *args: Any,
        **kwargs: Any,
    ) -> ModelResponse:
        if isinstance(input, list):
            input = images_as_user_messages(input)
        return await super().get_response(system_instructions, input, *args, **kwargs)


def mote_model(api: str, name: str, client: AsyncOpenAI) -> Model:
    if api == "responses":
        # What the SDK uses for ordinary Mote jobs; its tool results can hold images.
        return OpenAIResponsesModel(model=name, openai_client=client)
    return SeeingChatModel(model=name, openai_client=client)
