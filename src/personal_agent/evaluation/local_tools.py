"""Serve a FastMCP server as an MCP capability of a HUD environment on this machine."""

import asyncio
import socket
from typing import Any

from fastmcp import FastMCP
from hud import Environment
from hud.capabilities import Capability


def serve_tools(env: Environment, server: FastMCP, capability: str) -> None:
    """Start the server with the environment, on a free local port, and stop it with it."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    serving: list[asyncio.Task[Any]] = []

    @env.initialize
    async def up() -> None:
        if not serving:
            serving.append(
                asyncio.create_task(
                    server.run_async(
                        transport="http",
                        host="127.0.0.1",
                        port=port,
                        show_banner=False,
                        log_level="error",
                    )
                )
            )
            for _ in range(100):
                try:
                    _, writer = await asyncio.open_connection("127.0.0.1", port)
                except OSError:
                    await asyncio.sleep(0.1)
                else:
                    writer.close()
                    break
        env.add_capability(Capability.mcp(name=capability, url=f"http://127.0.0.1:{port}/mcp"))

    @env.shutdown
    async def down() -> None:
        while serving:
            serving.pop().cancel()
