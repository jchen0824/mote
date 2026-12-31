"""Compare HUD's stock agent and Mote on benchmark tasks, scored by each benchmark's grader."""

import argparse
import asyncio
import hashlib
import json
import os
from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from functools import partial
from itertools import product
from pathlib import Path
from typing import Any
from uuid import uuid4

from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from personal_agent import schema
from personal_agent.config import Settings
from personal_agent.metering import Budget, UsageMeter
from personal_agent.models import require_finished_output
from personal_agent.store import enqueue
from personal_agent.tools import ToolRegistry
from personal_agent.worker import run_once

from .cli import provenance, save_report
from .hud_adapter import configure_local_hud
from .spending import add_spending_arguments, model_price
from .tools_cli import evaluation_url, positive_seconds, require_idle, stop

GATEWAY = "https://inference.hud.ai"


def positive_count(value: str) -> int:
    count = int(value)
    if count <= 0:
        raise argparse.ArgumentTypeError("must be at least 1")
    return count


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Compare HUD's agent and Mote on tasks")
    what = result.add_mutually_exclusive_group(required=True)
    what.add_argument("--list-tasks", action="store_true", help="print the task slugs or ids")
    what.add_argument("--task", nargs="+", metavar="ID", help="HUD task slugs, or dataset task ids")
    what.add_argument(
        "--sample",
        type=positive_count,
        metavar="N",
        help="N random tasks that the benchmark's scorer can score here, of each local benchmark",
    )
    what.add_argument(
        "--stand-in",
        action="store_true",
        help="use a tiny local sheet instead of HUD, to check both arms and the model route",
    )
    result.add_argument("--taskset", default="SheetBench-50", help="HUD taskset name or id")
    result.add_argument(
        "--spreadsheetbench",
        type=Path,
        metavar="DIR",
        help="run SpreadsheetBench locally from this folder, which holds dataset.json",
    )
    result.add_argument(
        "--harbor",
        type=Path,
        nargs="+",
        metavar="DIR",
        help="run Harbor benchmarks locally; each folder holds the tasks of one benchmark",
    )
    result.add_argument(
        "--scorer", type=Path, metavar="DIR", help="SpreadsheetBench's own evaluation folder"
    )
    result.add_argument("--image", default="mote-spreadsheetbench", help="SpreadsheetBench image")
    result.add_argument("--seed", type=int, default=0, help="picks the --sample tasks")
    result.add_argument(
        "--arm",
        choices=("both", "hud", "mote", "self-check"),
        default="both",
        help="both is HUD's agent and Mote; self-check is Mote without and with an "
        "added instruction to check its own result",
    )
    result.add_argument(
        "--exclude",
        type=Path,
        nargs="+",
        default=[],
        metavar="REPORT",
        help="earlier report.json files whose tasks --sample must not draw again",
    )
    result.add_argument("--attempts", type=positive_count, default=1, help="attempts per arm")
    result.add_argument("--model", default="tencent/hy4-flash")
    result.add_argument("--base-url", default=GATEWAY, help="model endpoint")
    result.add_argument(
        "--api",
        choices=("chat", "responses"),
        default="chat",
        help="the endpoint's API for both arms; OpenAI's reasoning models need responses",
    )
    result.add_argument(
        "--api-key-env", default="HUD_API_KEY", help="variable that holds the endpoint's key"
    )
    result.add_argument("--max-turns", type=positive_count, default=200)
    result.add_argument(
        "--timeout", type=positive_seconds, default=1800, help="seconds per attempt"
    )
    add_spending_arguments(
        result,
        cap_help="stop the whole run's model calls at this estimated cost (default: %(default)s)",
    )
    result.add_argument("--output-dir", type=Path, default=Path("eval-results"))
    return result


async def execute(args: argparse.Namespace) -> int:
    load_dotenv()
    local = args.spreadsheetbench is not None
    if local and (args.stand_in or not args.scorer):
        raise ValueError("--spreadsheetbench needs --scorer, and does not go with --stand-in")
    if args.harbor and (local or args.stand_in):
        raise ValueError("--harbor does not go with --spreadsheetbench or --stand-in")
    if args.sample and not local and not args.harbor:
        raise ValueError("--sample needs --spreadsheetbench or --harbor")
    if args.exclude and not args.sample:
        raise ValueError("--exclude needs --sample")
    used = tasks_in(args.exclude)
    hosted_run = not (local or args.harbor or args.stand_in)
    if hosted_run and not os.getenv("HUD_API_KEY"):
        raise ValueError("Set HUD_API_KEY: HUD hosts the taskset and its browser")
    directory = args.output_dir.resolve() / str(uuid4())
    # HUD reads its settings on import, so its uploads are switched off first.
    await configure_local_hud(directory / "hud-traces")
    from hud import Taskset
    from hud.runtime import HUDRuntime, LocalRuntime

    from . import harbor
    from .spreadsheetbench import load_bench, sample, spreadsheet_task

    bench = load_bench(args.spreadsheetbench, args.scorer, args.image) if local else None
    pool = harbor.load_pool(args.harbor) if args.harbor else None
    if args.list_tasks:
        if pool is not None:
            names = list(pool.rows)
        elif bench is not None:
            names = list(bench.rows)
        else:
            hosted = await asyncio.to_thread(Taskset.from_api, args.taskset)
            names = [slug for slug, _ in hosted.items()]
        print("\n".join(names))
        return 0

    from openai import AsyncOpenAI

    from .sheet_stand_in import stand_in_task
    from .sheetbench import ARMS

    key = os.getenv(args.api_key_env)
    if not key:
        raise ValueError(f"Set {args.api_key_env} to the key for {args.base_url}")
    price = model_price(args, args.model)
    # Both arms and every attempt draw on one budget.
    budget = Budget(args.max_cost_usd)
    arms = ARMS[args.arm]
    # Each task with the function that builds it, given the attempt's folder.
    plan: list[tuple[str, Callable[[Path], Any]]] = []
    skipped: list[str] = []
    if bench is not None:
        if args.sample:
            rows, skipped = await sample(bench, args.sample, args.seed, used)
        else:
            rows = [bench.rows[task_id] for task_id in args.task]
        plan = [(row.id, partial(spreadsheet_task, bench, row)) for row in rows]
    elif pool is not None:
        if args.sample:
            chosen, skipped = await harbor.sample(pool, args.sample, args.seed, used)
        else:
            chosen = [pool.rows[task_id] for task_id in args.task]
        plan = [(row.id, partial(harbor.harbor_task, row)) for row in chosen]
    elif args.stand_in:
        plan = [("stand-in", lambda folder: stand_in_task())]
    else:
        taskset = await asyncio.to_thread(Taskset.from_api, args.taskset)
        plan = [(slug, partial(same_task, taskset[slug])) for slug in args.task]
    engine = create_async_engine(evaluation_url()) if arms != ("hud",) else None
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "report.json"
    attempts: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "status": "running",
        "provenance": provenance(),
        "taskset": taskset_name(args),
        "spreadsheetbench": spreadsheetbench_report(args, bench, skipped, used),
        "harbor": harbor_report(args, pool, skipped, used),
        "model": args.model,
        "base_url": args.base_url,
        "api": args.api,
        "model_price": asdict(price) if price else None,
        "limits": {
            "max_turns": args.max_turns,
            "timeout_seconds": args.timeout,
            "max_cost_usd": args.max_cost_usd,
        },
        "attempts": attempts,
    }
    try:
        if engine is not None:
            await schema.migrate(engine)
            await require_idle(engine)
        async with AsyncOpenAI(api_key=key, base_url=args.base_url) as client:
            runs = product(plan, range(1, args.attempts + 1), arms)
            for index, ((task_id, build), number, arm) in enumerate(runs, 1):
                if budget.exhausted:
                    # A refused attempt says nothing about the agent, so none is started.
                    report["status"] = "stopped_at_cap"
                    break
                folder = directory / f"{index:03d}-{arm}"
                folder.mkdir(mode=0o700)
                task = build(folder)
                print(f"Starting {arm} attempt {number} on {task_id}", flush=True)
                meter = UsageMeter(price, budget)
                agent = build_agent(args, arm, client, meter, engine, folder)
                runtime = (
                    HUDRuntime() if task.environment is None else LocalRuntime(task.environment)
                )
                job = await task.run(agent, runtime=runtime)
                [trace] = job.traces
                usage = meter.summary()
                attempts.append(
                    {
                        "task": task_id,
                        "environment": task.env,
                        "task_sha256": task_hash(task),
                        "arm": arm,
                        "attempt": number,
                        # A grade that errored is a missing score, not a zero.
                        "score": None if trace.grade.is_error else trace.reward,
                        "status": trace.status,
                        "stop_reason": trace.stop_reason,
                        "error": trace.error,
                        "agent_seconds": round(agent.seconds, 1),
                        "turns": usage["model_calls"],
                        "model_usage": usage,
                        "trace_id": trace.trace_id,
                        "folder": folder.name,
                    }
                )
                save_report(path, report)
                print(summary_line(attempts[-1]), flush=True)
        report["arms"] = {arm: arm_summary(attempts, arm) for arm in arms}
        if report["status"] == "running":
            report["status"] = "completed"
        unfinished = report["status"] != "completed"
        return int(
            unfinished or any(a["score"] is None or a["status"] != "completed" for a in attempts)
        )
    finally:
        if report["status"] == "running":
            report["status"] = "failed"
        save_report(path, report)
        if engine is not None:
            await engine.dispose()
        print(f"Report: {path}")


def same_task(task: Any, folder: Path) -> Any:
    return task


def task_hash(task: Any) -> str:
    """Task arguments can hold the grader's inputs: keep a hash, not the values."""
    row = json.dumps(task.model_dump(mode="json", exclude_none=True), sort_keys=True)
    return hashlib.sha256(row.encode()).hexdigest()


def tasks_in(reports: list[Path]) -> frozenset[str]:
    return frozenset(
        attempt["task"] for path in reports for attempt in json.loads(path.read_text())["attempts"]
    )


def taskset_name(args: argparse.Namespace) -> str:
    if args.spreadsheetbench is not None:
        return "SpreadsheetBench Verified"
    if args.harbor:
        return "Harbor: " + ", ".join(folder.name for folder in args.harbor)
    return "stand-in" if args.stand_in else str(args.taskset)


def spreadsheetbench_report(
    args: argparse.Namespace, bench: Any, skipped: list[str], used: frozenset[str]
) -> dict[str, Any] | None:
    if bench is None:
        return None
    return {
        "sha256": bench.sha256,
        "image": bench.image,
        "sample": args.sample,
        "seed": args.seed if args.sample else None,
        "skipped_as_unscorable": skipped,
        "excluded": sorted(used),
    }


def harbor_report(
    args: argparse.Namespace, pool: Any, skipped: list[str], used: frozenset[str]
) -> dict[str, Any] | None:
    if pool is None:
        return None
    return {
        "sha256": pool.sha256,
        "sample_per_benchmark": args.sample,
        "seed": args.seed if args.sample else None,
        "skipped_as_unscorable": skipped,
        "excluded": sorted(used),
    }


def build_agent(
    args: argparse.Namespace,
    arm: str,
    client: Any,
    meter: UsageMeter,
    engine: AsyncEngine | None,
    folder: Path,
) -> Any:
    from hud.agents.types import AgentConfig, OpenAIChatConfig, OpenAIConfig

    from .sheetbench import MoteAgent, StockAgent, StockResponsesAgent, mote_model

    if arm == "hud":
        responses = args.api == "responses"
        config = (OpenAIConfig if responses else OpenAIChatConfig)(
            model=args.model,
            model_client=client,
            max_steps=args.max_turns,
            timeout_seconds=args.timeout,
        )
        return (StockResponsesAgent if responses else StockAgent)(config, meter)
    assert engine is not None
    from personal_agent.runtime import SandboxRunner

    settings = Settings(
        database_url=engine.url.render_as_string(hide_password=False),
        data_dir=folder / "workspace",
        model=args.model,
        image=os.getenv("SANDBOX_IMAGE", "python:3.12-slim"),
    )
    model = mote_model(args.api, args.model, client)

    async def work(prompt: str, registry: ToolRegistry) -> str:
        runner = SandboxRunner(
            settings,
            engine,
            tools=registry,
            meter=meter,
            model=model,
            max_turns=args.max_turns,
            workspace=False,
            check_result=arm == "mote-checked",
        )
        answers: list[str] = []

        async def run(job: Any) -> str:
            if job["id"] != job_id:
                raise RuntimeError("The evaluation database was given another job mid-run")
            answers.append(require_finished_output(await runner(job)))
            return answers[-1]

        job_id = await enqueue(engine, prompt, datetime.now(UTC), f"sheetbench-{uuid4()}")
        try:
            await run_once(engine, run)
        finally:
            # A timeout cancels the run and would leave this job for the next attempt to claim.
            await asyncio.shield(stop(engine, job_id, "evaluation_stopped"))
        if not answers:
            raise RuntimeError("Another worker holds this evaluation database")
        return answers[0]

    return MoteAgent(AgentConfig(timeout_seconds=args.timeout), work, folder)


def arm_summary(attempts: list[dict[str, Any]], arm: str) -> dict[str, Any]:
    scores = [a["score"] for a in attempts if a["arm"] == arm and a["score"] is not None]
    return {
        "attempts": sum(a["arm"] == arm for a in attempts),
        "scored": len(scores),
        "mean_score": sum(scores) / len(scores) if scores else None,
        "turns": sum(a["turns"] for a in attempts if a["arm"] == arm),
        "agent_seconds": round(sum(a["agent_seconds"] for a in attempts if a["arm"] == arm), 1),
    }


def summary_line(attempt: dict[str, Any]) -> str:
    score = "none" if attempt["score"] is None else f"{attempt['score']:.3f}"
    cost = attempt["model_usage"]["cost_usd"]
    return (
        f"{attempt['arm']} on {attempt['task']}: score={score}, "
        f"{attempt['stop_reason'] or attempt['status']}, turns={attempt['turns']}, "
        f"{attempt['agent_seconds']}s, cost={'unknown' if cost is None else f'${cost:.4f}'}"
    )


def main() -> None:
    try:
        raise SystemExit(asyncio.run(execute(parser().parse_args())))
    except (KeyError, ValueError) as error:
        raise SystemExit(str(error)) from error
