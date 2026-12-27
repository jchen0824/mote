"""One real worker, driven a step at a time against real PostgreSQL.

Everything that decides what a job may do is Mote's own code: `worker.run_once`,
`runtime.SandboxRunner` with its resume of a paused run, the tools `build_tools` makes,
`control.invoke_tool`, and the Agents SDK's runner. Three things outside it are stand-ins:
the model, which waits for the test to say what it does next; the MCP server, which
journals each call; and the Docker sandbox, which these jobs never use.

A worker stops at a known point after every step: in a model turn, dead, or finished. So a
test can put an event, a decision or a second worker between any two of them.
"""

import asyncio
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Literal
from uuid import uuid4

from agents import Agent, Model, ModelResponse, Usage
from agents.testing import assistant_message, function_call
from agents.testing.sandbox import scripted_sandbox_session
from mcp.types import CallToolResult, TextContent
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.util import await_only

from personal_agent import runtime
from personal_agent.config import Settings
from personal_agent.store import record_answer
from personal_agent.worker import run_once

# How the server ends a call: "dies" means it did the work and the worker died waiting.
ServerEnd = Literal["answers", "reports_error", "dies"]
# A step that takes this long is stuck, for example on a lock nobody will release.
STUCK_AFTER_S = 20

TOOLS = """
[[provider]]
id = "desk"
kind = "mcp_stdio"
command = "never-started"
allow = ["post", "stamp"]
[provider.tools.post]
effect = "external"
approval = "always"
[provider.tools.stamp]
effect = "external"
approval = "never"
"""
POST, STAMP = "desk__post", "desk__stamp"
SCHEMA = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}


class ProcessGone(Exception):
    """Stops code of a dead worker that asyncio cannot cancel, such as a shielded write."""


class ModelFailed(Exception):
    """The model call failed, as the test told it to."""


@dataclass(frozen=True)
class Ask:
    """One tool call the model makes. The provider's call id may repeat across turns."""

    tool: str
    text: str
    call_id: str


@dataclass
class ServerCall:
    """One call that reached the MCP server."""

    worker: str
    job_id: str
    tool: str
    arguments: dict[str, object]
    end: ServerEnd
    # The worker died in the same step, so whether Mote recorded the call is unknown.
    in_doubt: bool = False


_current: ContextVar["Worker"] = ContextVar("worker")


class _Model(Model):
    async def get_response(self, *args, **kwargs):
        return ModelResponse(
            output=await _current.get().next_turn(), usage=Usage(), response_id=None
        )

    def stream_response(self, *args, **kwargs):
        raise NotImplementedError


class _SandboxClient:
    def __init__(self, docker):
        pass

    async def create(self, **options):
        return scripted_sandbox_session([])


class _Docker:
    def close(self):
        pass


async def _connect_servers(stack, registry):
    worker = _current.get()
    return {
        tool: runtime.RemoteTool(client=worker, name=tool, description=tool, schema=SCHEMA)
        for tool in (POST, STAMP)
    }


def install(monkeypatch) -> None:
    """Swap the model, the MCP connection and the sandbox for the stand-ins above."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setattr(runtime, "connect_servers", _connect_servers)
    monkeypatch.setattr(runtime, "from_env", _Docker)
    monkeypatch.setattr(runtime, "DockerSandboxClient", _SandboxClient)
    monkeypatch.setattr(
        runtime,
        "SandboxAgent",
        lambda **options: Agent(name=options["name"], model=_Model(), tools=options["tools"]),
    )


@dataclass
class Worker:
    """One `personal-agent worker` process handling one `run_once`."""

    name: str
    database: str
    admin: AsyncEngine
    tools: runtime.ToolRegistry
    directory: Path
    calls: list[ServerCall] = field(default_factory=list)
    job_id: str | None = None
    # The pause this worker's run resumed from, which the test fills in.
    pause_id: str | None = None
    # The worker still holds the session that owns the workspace lock.
    has_session: bool = True
    # The process is gone, or about to be: none of its statements goes through.
    dying: bool = False

    async def start(self, server: ServerEnd, die_at: int | None) -> None:
        self.engine = create_async_engine(
            self.database, connect_args={"server_settings": {"application_name": self.name}}
        )
        event.listen(self.engine.sync_engine, "before_cursor_execute", self._database_step)
        event.listen(self.engine.sync_engine, "commit", self._database_step)
        self.stopped = asyncio.Event()
        self.dead = asyncio.Event()
        self.turn: asyncio.Future | None = None
        settings = Settings(self.database, self.directory / uuid4().hex, "scripted", "unused")
        runner = runtime.SandboxRunner(
            settings,
            self.engine,
            tools=self.tools,
            on_answer=partial(record_answer, self.engine),
        )

        async def run(job):
            self.job_id = job["id"]
            return await runner(job)

        async def process():
            _current.set(self)
            return await run_once(self.engine, run)

        await self._step(
            server, die_at, lambda: setattr(self, "task", asyncio.create_task(process()))
        )

    async def ask(self, asks: Sequence[Ask], server: ServerEnd, die_at: int | None) -> None:
        output = [function_call(a.tool, {"text": a.text}, call_id=a.call_id) for a in asks]
        await self._step(server, die_at, lambda: self.turn.set_result(output))

    async def finish(self, die_at: int | None = None) -> None:
        await self._step(
            "answers", die_at, lambda: self.turn.set_result([assistant_message("Done.")])
        )

    async def fail(self) -> None:
        await self._step("answers", None, lambda: self.turn.set_exception(ModelFailed()))

    async def die(self) -> None:
        """Kill the process: its sessions drop at once and nothing it started goes on."""
        self.dying = True
        await self._drop_sessions()
        self.dead.set()
        self.task.cancel()
        await self._exit()

    async def lose_session(self) -> None:
        """Drop only the session that holds the workspace lock. The run does not notice."""
        dropped = await self._drop_sessions(
            "AND pid IN (SELECT pid FROM pg_locks WHERE locktype = 'advisory')"
        )
        assert dropped == 1, "the worker held no workspace lock"
        self.has_session = False

    @property
    def gone(self) -> bool:
        return self.task.done()

    @property
    def result(self) -> object:
        """What `run_once` returned or raised, or None for a worker that died."""
        if self.task.cancelled():
            return None
        return self.task.exception() or self.task.result()

    async def _step(self, server, die_at, act) -> None:
        self.server, self.die_at = server, die_at
        first_call = len(self.calls)
        self.stopped.clear()
        act()
        stopped = asyncio.create_task(self.stopped.wait())
        done, _ = await asyncio.wait(
            {self.task, stopped}, timeout=STUCK_AFTER_S, return_when=asyncio.FIRST_COMPLETED
        )
        stopped.cancel()
        assert done, f"{self.name} is stuck"
        if self.dying:
            await self.die()
            for call in self.calls[first_call:]:
                call.in_doubt = True
        elif self.gone:
            await self._exit()
        self.die_at = None

    async def _exit(self) -> None:
        await asyncio.wait({self.task})
        await self.engine.dispose()
        # The server frees a closed session's locks a moment after the client is gone.
        await self._drop_sessions()

    async def _drop_sessions(self, which: str = "") -> int:
        """End this worker's database sessions and wait until the server has let them go."""
        query = text(
            "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity "
            f"WHERE datname = current_database() AND application_name = :name {which}"
        )
        async with self.admin.connect() as connection:
            # A transaction would see the same pg_stat_activity rows on every look.
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            dropped = left = await connection.scalar(query, {"name": self.name})
            while left:
                await asyncio.sleep(0.002)
                left = await connection.scalar(query, {"name": self.name})
            return dropped

    def _database_step(self, *_) -> None:
        """Die just before statement or commit number `die_at` of this step."""
        if self.die_at is not None:
            self.die_at -= 1
            self.dying = self.dying or self.die_at <= 0
        if self.dying:
            self.stopped.set()
            await_only(self.dead.wait())
            raise ProcessGone

    async def next_turn(self):
        self.turn = asyncio.get_running_loop().create_future()
        self.stopped.set()
        return await self.turn

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        """Stand in for the MCP client: journal the call, then end it as the step says."""
        self.calls.append(ServerCall(self.name, self.job_id, name, arguments, self.server))
        if self.server == "dies":
            self.dying = True
            self.stopped.set()
            await self.dead.wait()
            raise ProcessGone
        return CallToolResult(
            content=[TextContent(type="text", text="done")],
            is_error=self.server == "reports_error",
        )
