"""A tiny local spreadsheet environment, to test both SheetBench arms without HUD's service.

It is not SheetBench and its scores mean nothing about spreadsheet skill. It has the same
shape: tools behind an MCP capability, a screenshot, and a grader the agent cannot reach.
"""

import asyncio
import base64
import socket
import struct
import zlib
from collections.abc import AsyncGenerator
from typing import Any

from fastmcp import FastMCP
from fastmcp.utilities.types import Image
from hud import Environment
from hud.capabilities import Capability
from hud.eval.task import Task

INPUT = {"A1": "Category", "B1": "Amount", "A2": "Rent", "B2": "40", "A3": "Food", "B3": "2"}
EXPECTED = {"A1": "42", "A2": "2"}
PROMPT = (
    "The INPUT sheet lists categories and amounts. In the ANSWER sheet, put the total amount "
    "in A1 and the number of categories in A2."
)


def _pixel() -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 2, 0, 0, 0)
    pixels = zlib.compress(b"\x00\xff\xff\xff")
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


SCREENSHOT = _pixel()
SCREENSHOT_BASE64 = base64.b64encode(SCREENSHOT).decode()


def stand_in_task() -> Task:
    """Build a fresh environment, so attempts share no sheet, and return its one task."""
    answer: dict[str, str] = {}
    server = FastMCP(name="stand-in-sheet")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    env = Environment(name="sheet-stand-in", version="1")
    serving: list[asyncio.Task[Any]] = []

    @server.tool
    def read_input() -> dict[str, str]:
        """Read every filled cell of the INPUT sheet."""
        return INPUT

    @server.tool
    def write_answer(cell: str, value: str) -> str:
        """Write one cell of the ANSWER sheet."""
        answer[cell.upper()] = value
        return f"ANSWER!{cell.upper()} = {value}"

    @server.tool
    def screenshot() -> Image:
        """Take a screenshot of the browser."""
        return Image(data=SCREENSHOT, format="png")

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
        env.add_capability(Capability.mcp(name="browser", url=f"http://127.0.0.1:{port}/mcp"))

    @env.shutdown
    async def down() -> None:
        while serving:
            serving.pop().cancel()

    @env.template()
    async def totals() -> AsyncGenerator[str | float, str]:
        answer.clear()
        yield PROMPT
        yield sum(answer.get(cell) == value for cell, value in EXPECTED.items()) / len(EXPECTED)

    task: Task = totals()
    return task
