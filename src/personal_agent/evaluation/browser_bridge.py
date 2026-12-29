"""Present one HUD capability as a local stdio MCP server, the kind Mote's registry runs.

Run as `python -m personal_agent.evaluation.browser_bridge URL`. It only forwards, so
every browser call still passes through Mote's own `control.invoke_tool` and audit log.
"""

import asyncio
import os
import sys

from fastmcp import Client
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from fastmcp.server import create_proxy

TOKEN_ENV = "MOTE_BROWSER_TOKEN"


async def serve(url: str, transport: str) -> None:
    wire = SSETransport if transport == "sse" else StreamableHttpTransport
    # Connect once for the whole run, as HUD's own agent does, so a server with sessions
    # keeps this one. Given an unconnected client, the proxy would reconnect for every call.
    async with Client(wire(url, auth=os.getenv(TOKEN_ENV))) as client:
        await create_proxy(client, name="hud-browser").run_async(
            transport="stdio", show_banner=False
        )


if __name__ == "__main__":
    asyncio.run(serve(sys.argv[1], sys.argv[2]))
