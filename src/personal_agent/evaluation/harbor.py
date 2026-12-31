"""Harbor tasks as local HUD environments, scored by each task's own verifier.

Harbor is a common format for agent benchmarks: an instruction, a container image and a test
script. The agent gets one tool, which runs shell commands in the task's container without
network. The tests and the reference solution enter that container only after the agent has
finished. The tasks are downloaded by the operator, not shipped here.
"""

import asyncio
import hashlib
import random
import tomllib
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastmcp import FastMCP
from hud import Environment
from hud.eval.task import Task

from .local_tools import serve_tools
from .spreadsheetbench import CODE_SECONDS, capped, docker, limits

REWARD = "/logs/verifier/reward.txt"
VERIFIER_SECONDS = 600
# MedAgentBench's records server starts with the first login shell and needs up to a minute.
# Neither arm should spend its turns waiting for it.
READY = {"medagentbench": "curl -fs -o /dev/null --max-time 5 http://127.0.0.1:8080/fhir/metadata"}

PROMPT = """{instruction}

Use the run_command tool to do this. It runs a shell command in the environment that this task \
describes, which has no internet access."""


@dataclass(frozen=True)
class HarborTask:
    id: str
    family: str
    instruction: str
    folder: Path


@dataclass(frozen=True)
class Pool:
    rows: dict[str, HarborTask]
    # One hash per benchmark, over every file of its tasks.
    sha256: dict[str, str]


def digest(folder: Path) -> str:
    result = hashlib.sha256()
    for path in sorted(p for p in folder.rglob("*") if p.is_file()):
        result.update(f"{path.relative_to(folder)}\0".encode())
        result.update(hashlib.sha256(path.read_bytes()).digest())
    return result.hexdigest()


def load_pool(folders: list[Path]) -> Pool:
    """Read benchmarks, each a folder of Harbor tasks; a task's id is `benchmark/task`."""
    if len({folder.name for folder in folders}) < len(folders):
        raise ValueError("Two Harbor benchmarks have the same folder name")
    rows: dict[str, HarborTask] = {}
    for folder in folders:
        found = sorted(path.parent for path in folder.glob("*/instruction.md"))
        if not found:
            raise ValueError(f"No Harbor tasks in {folder}")
        for path in found:
            if not (path / "tests" / "test.sh").is_file():
                raise ValueError(f"Harbor task without tests/test.sh: {path}")
            row = HarborTask(
                f"{folder.name}/{path.name}",
                folder.name,
                (path / "instruction.md").read_text(),
                path.resolve(),
            )
            rows[row.id] = row
    return Pool(rows, {folder.name: digest(folder) for folder in folders})


def image_name(row: HarborTask) -> str:
    """The image the task names, or one named after the build files it brings."""
    given = tomllib.loads((row.folder / "task.toml").read_text()).get("environment", {})
    if "docker_image" in given:
        return str(given["docker_image"])
    return f"mote-harbor-{row.family}:{digest(row.folder / 'environment')[:16]}"


async def ensure_image(row: HarborTask) -> str:
    image = image_name(row)
    if await docker("images", "--quiet", image.removeprefix("docker.io/")):
        return image
    if not image.startswith("mote-harbor-"):
        await docker("pull", "--quiet", image, seconds=1800)
    else:
        environment = str(row.folder / "environment")
        await docker("build", "--tag", image, environment, seconds=1800)
    return image


async def start(row: HarborTask, container: str) -> None:
    image = await ensure_image(row)
    # The container ends by itself if this process dies before removing it.
    keep = ("--detach", "--name", container, "--entrypoint", "sleep", image, "7200")
    await docker("run", *limits(memory="4g", pids=1024), *keep)
    await docker("exec", container, "mkdir", "-p", "/logs/verifier")
    if row.family in READY:
        wait = f"until {READY[row.family]}; do sleep 1; done"
        await docker("exec", container, "bash", "-lc", wait, seconds=180)


async def verify(row: HarborTask, container: str) -> tuple[float, str]:
    """Run the task's own tests in its container; return the reward and what they printed."""
    # Whatever the agent left at these paths must not count as tests or as a reward.
    await docker("exec", container, "rm", "-rf", "/tests", REWARD)
    await docker("cp", f"{row.folder / 'tests'}/.", f"{container}:/tests")
    printed = await docker(
        *("exec", container, "bash", "-lc"),
        f"timeout -k 5 {VERIFIER_SECONDS} bash /tests/test.sh 2>&1 | tail -c 20000",
        seconds=VERIFIER_SECONDS + 30,
    )
    # A verifier that wrote no reward raises here: a missing score, not a zero.
    reward = float(await docker("exec", container, "cat", REWARD))
    return reward, printed.decode(errors="replace")


async def scorable(row: HarborTask) -> bool:
    """Whether the tests reject untouched work here and accept the reference solution."""
    container = f"harbor-check-{uuid4()}"
    try:
        await start(row, container)
        before, _ = await verify(row, container)
        await docker("exec", container, "rm", "-rf", "/tests")
        await docker("cp", f"{row.folder / 'solution'}/.", f"{container}:/solution")
        solve = f"timeout -k 5 {VERIFIER_SECONDS} bash /solution/solve.sh >/dev/null 2>&1"
        await docker(
            "exec", container, "bash", "-lc", f"{solve} || true", seconds=VERIFIER_SECONDS + 30
        )
        after, _ = await verify(row, container)
    except (RuntimeError, TimeoutError, ValueError):
        return False
    finally:
        await remove(container)
    return before == 0 and after == 1


async def remove(container: str) -> None:
    await docker("rm", "--force", container)


async def sample(
    pool: Pool, count: int, seed: int, used: frozenset[str] = frozenset()
) -> tuple[list[HarborTask], list[str]]:
    """Take the first `count` scorable tasks of each benchmark, in a seeded order."""
    chosen: list[HarborTask] = []
    skipped: list[str] = []
    for family in pool.sha256:
        order = sorted(row.id for row in pool.rows.values() if row.family == family)
        order = [task_id for task_id in order if task_id not in used]
        random.Random(seed).shuffle(order)
        taken = 0
        for task_id in order:
            if taken == count:
                break
            if await scorable(pool.rows[task_id]):
                chosen.append(pool.rows[task_id])
                taken += 1
            else:
                skipped.append(task_id)
        if taken < count:
            raise ValueError(f"Only {taken} tasks of {family} can be scored here")
    return chosen, skipped


def harbor_task(row: HarborTask, folder: Path) -> Task:
    """Build a fresh environment for one attempt; the tests' output is kept in `folder`."""
    container = f"harbor-{uuid4()}"
    server = FastMCP(name="harbor")
    env = Environment(name="harbor-local", version="1")
    started: list[Any] = []

    @server.tool
    async def run_command(command: str) -> str:
        """Run a bash command and return what it prints.

        Each call is a new shell; only files persist between calls. A command is stopped
        after 45 seconds and long output is cut.
        """
        run = f"timeout -k 2 {CODE_SECONDS} bash -l -s"
        return await capped(container, run, command, "[the command printed nothing]", shell="bash")

    @env.initialize
    async def up() -> None:
        if not started:
            started.append(True)
            await start(row, container)

    @env.shutdown
    async def down() -> None:
        if started:
            started.clear()
            await remove(container)

    serve_tools(env, server, "harbor")

    @env.template()
    async def solve(task_id: str) -> AsyncGenerator[str | float, str]:
        yield PROMPT.format(instruction=row.instruction.rstrip())
        reward, printed = await verify(row, container)
        await asyncio.to_thread(partial((folder / "verifier.txt").write_text, printed))
        yield reward

    task: Task = solve(task_id=row.id)
    return task
