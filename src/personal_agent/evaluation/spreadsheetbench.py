"""SpreadsheetBench tasks as local HUD environments, scored by the benchmark's own code.

The agent gets one tool, which runs Python in a container that holds only the starting
workbook. The answer workbook and the scorer stay on the host, and scoring runs in another
container. The dataset and the scorer are downloaded by the operator, not shipped here.
"""

import asyncio
import hashlib
import json
import random
import tempfile
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastmcp import FastMCP
from hud import Environment
from hud.eval.task import Task

from .local_tools import serve_tools

INPUT, OUTPUT = "/work/input.xlsx", "/work/output.xlsx"
# Under the 60 seconds Mote waits for an MCP call.
CODE_SECONDS = 45
SHOWN_CHARACTERS = 10_000
WORKBOOK_BYTES = 50_000_000
SCORER_FILES = ("evaluation.py", "open_spreadsheet.py")

# The benchmark's own multi-round prompt, shortened, with a tool in place of code blocks.
PROMPT = """You are a spreadsheet expert who can manipulate spreadsheets through Python code.

Solve this spreadsheet manipulation question.

### instruction
{instruction}

### spreadsheet_path
{input}

### instruction_type
{instruction_type}

### answer_position
{answer_position}

### output_path
{output}

The answer position is the cell position to fill, or for Sheet-Level Manipulation the maximum \
range of cells to modify. You only need to modify or fill in values within it.

Use the run_python tool to read the spreadsheet and to write the solution. Python has openpyxl \
and pandas, and LibreOffice is installed as soffice. Save the modified spreadsheet at the \
output path: only that file is checked. Formulas are recalculated in LibreOffice before the \
cell values are compared."""

# Runs in the scoring container. A comparison that raises counts as wrong, as it does in the
# benchmark's own loop.
SCORE = """
import contextlib, io, json, shutil, sys
sys.path.insert(0, "/scorer")
import evaluation, open_spreadsheet
kind, position = sys.argv[1:]
shutil.copy("/given/output.xlsx", "/tmp/output.xlsx")
with contextlib.redirect_stdout(io.StringIO()):
    opened = open_spreadsheet.just_open_libreoffice("/tmp/output.xlsx", "soffice")
    try:
        passed, _ = evaluation.compare_workbooks(
            "/answer.xlsx", "/tmp/output.xlsx", kind, position
        )
    except Exception:
        passed = False
print(json.dumps({"passed": bool(passed), "recalculated": bool(opened)}))
"""


@dataclass(frozen=True)
class Row:
    id: str
    instruction: str
    kind: str
    position: str
    start: Path
    answer: Path


@dataclass(frozen=True)
class Bench:
    rows: dict[str, Row]
    scorer: Path
    image: str
    sha256: dict[str, str]


def load_bench(dataset: Path, scorer: Path, image: str) -> Bench:
    """Read the verified set, leaving out the tasks its authors marked as excluded."""
    index = dataset / "dataset.json"
    files = {"dataset.json": index, **{name: scorer / name for name in SCORER_FILES}}
    for path in files.values():
        if not path.is_file():
            raise ValueError(f"SpreadsheetBench file not found: {path}")
    rows = {}
    for entry in json.loads(index.read_text()):
        if "exclude" in entry:
            continue
        folder = dataset / "spreadsheet" / str(entry["id"])
        # Most are named 1_ID_init.xlsx; a few are initial.xlsx or carry another task's id.
        [start], [answer] = (sorted(folder.glob(f"*{kind}*.xlsx")) for kind in ("init", "golden"))
        rows[str(entry["id"])] = Row(
            str(entry["id"]),
            entry["instruction"],
            entry["instruction_type"],
            entry["answer_position"],
            start.resolve(),
            answer.resolve(),
        )
    hashes = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in files.items()}
    return Bench(rows, scorer.resolve(), image, hashes)


async def docker(*args: str, stdin: bytes = b"", seconds: float = 120) -> bytes:
    process = await asyncio.create_subprocess_exec(
        "docker",
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(seconds):
            stdout, stderr = await process.communicate(stdin)
    except BaseException:
        if process.returncode is None:
            process.kill()
            await process.wait()
        raise
    if process.returncode:
        raise RuntimeError(f"docker {args[0]} failed: {stderr.decode(errors='replace')[-500:]}")
    return stdout


def limits(memory: str = "2g", pids: int = 256) -> list[str]:
    """No network, no capabilities and bounded resources for code nobody has read."""
    return [
        *("--rm", "--init", "--network", "none", "--cap-drop", "ALL"),
        *("--security-opt", "no-new-privileges"),
        *("--memory", memory, "--pids-limit", str(pids)),
    ]


async def capped(container: str, run: str, stdin: str, empty: str, shell: str = "sh") -> str:
    """Run a program that stops itself with `timeout`, and return its output, cut to size."""
    printed = await docker(
        *("exec", "--interactive", container, shell, "-c"),
        f"{{ {run} 2>&1; "
        f"[ $? -ne 124 ] || echo '[stopped after {CODE_SECONDS} seconds]'; }} "
        f"| head -c {4 * SHOWN_CHARACTERS}",
        stdin=stdin.encode(errors="replace"),
    )
    text = printed.decode(errors="replace")
    if len(text) > SHOWN_CHARACTERS:
        return f"{text[:SHOWN_CHARACTERS]}\n[output cut at {SHOWN_CHARACTERS} characters]"
    return text or empty


def put_workbook(folder: Path, workbook: bytes) -> None:
    folder.chmod(0o755)
    (folder / "output.xlsx").write_bytes(workbook)


async def score(bench: Bench, row: Row, workbook: bytes) -> bool:
    """Recalculate a workbook in LibreOffice and compare it with the benchmark's scorer."""
    with tempfile.TemporaryDirectory() as folder:
        await asyncio.to_thread(put_workbook, Path(folder), workbook)
        printed = await docker(
            "run",
            *limits(),
            *("--volume", f"{folder}:/given:ro"),
            *("--volume", f"{bench.scorer}:/scorer:ro"),
            *("--volume", f"{row.answer}:/answer.xlsx:ro"),
            bench.image,
            *("python", "-W", "ignore", "-c", SCORE, row.kind, row.position),
            seconds=180,
        )
    return bool(json.loads(printed)["passed"])


async def scorable(bench: Bench, row: Row) -> bool:
    """Whether the scorer accepts the answer workbook here and rejects the untouched one."""
    answer, start = await asyncio.gather(
        score(bench, row, row.answer.read_bytes()), score(bench, row, row.start.read_bytes())
    )
    return answer and not start


async def sample(
    bench: Bench, count: int, seed: int, used: frozenset[str] = frozenset()
) -> tuple[list[Row], list[str]]:
    """Take the first scorable tasks of a seeded shuffle; also return the ones passed over.

    Tasks in `used` are never drawn, so a fix is not tested on the tasks that inspired it.
    """
    order = sorted(set(bench.rows) - used)
    random.Random(seed).shuffle(order)
    chosen: list[Row] = []
    skipped: list[str] = []
    for task_id in order:
        if len(chosen) == count:
            break
        if await scorable(bench, bench.rows[task_id]):
            chosen.append(bench.rows[task_id])
        else:
            skipped.append(task_id)
    if len(chosen) < count:
        raise ValueError(f"Only {len(chosen)} tasks can be scored here")
    return chosen, skipped


def spreadsheet_task(bench: Bench, row: Row, folder: Path) -> Task:
    """Build a fresh environment for one attempt; the agent's workbook is kept in `folder`."""
    container = f"spreadsheetbench-{uuid4()}"
    server = FastMCP(name="spreadsheet")
    env = Environment(name="spreadsheetbench-local", version="1")
    started: list[Any] = []

    @server.tool
    async def run_python(code: str) -> str:
        """Run a Python program and return what it prints.

        Each call is a new process; only files persist between calls. Print what you need
        to see. A program is stopped after 45 seconds and long output is cut.
        """
        run = f"timeout -k 2 {CODE_SECONDS} python -W ignore -"
        return await capped(container, run, code, "[the program printed nothing]")

    @env.initialize
    async def up() -> None:
        if not started:
            started.append(True)
            # The container ends by itself if this process dies before removing it.
            command = (*limits(), "--detach", "--name", container, bench.image, "sleep", "7200")
            await docker("run", *command)
            await docker(
                *("exec", "--interactive", container, "sh", "-c", f"cat > {INPUT}"),
                stdin=row.start.read_bytes(),
            )

    @env.shutdown
    async def down() -> None:
        if started:
            started.clear()
            await docker("rm", "--force", container)

    serve_tools(env, server, "spreadsheet")

    async def saved() -> bytes | None:
        """The agent's workbook, or None when there is no regular file to score."""
        printed = await docker(
            *("exec", container, "sh", "-c"),
            f"if [ -f {OUTPUT} ]; then head -c {WORKBOOK_BYTES} {OUTPUT}; fi",
        )
        return printed or None

    @env.template()
    async def solve(task_id: str) -> AsyncGenerator[str | float, str]:
        yield PROMPT.format(
            instruction=row.instruction,
            input=INPUT,
            instruction_type=row.kind,
            answer_position=row.position,
            output=OUTPUT,
        )
        workbook = await saved()
        if workbook is not None:
            await asyncio.to_thread((folder / "output.xlsx").write_bytes, workbook)
        yield float(workbook is not None and await score(bench, row, workbook))

    task: Task = solve(task_id=row.id)
    return task
