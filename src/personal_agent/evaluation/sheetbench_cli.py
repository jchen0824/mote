"""Compare HUD's stock agent and Mote on one SheetBench task, scored by HUD's grader."""

import argparse
import asyncio
import hashlib
import json
import os
from dataclasses import asdict
from datetime import UTC, datetime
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
    result = argparse.ArgumentParser(description="Compare HUD's agent and Mote on one HUD task")
    what = result.add_mutually_exclusive_group(required=True)
    what.add_argument("--list-tasks", action="store_true", help="print the taskset's task slugs")
    what.add_argument("--task", help="the slug of one HUD task")
    what.add_argument(
        "--stand-in",
        action="store_true",
        help="use a tiny local sheet instead of HUD, to check both arms and the model route",
    )
    result.add_argument("--taskset", default="SheetBench-50", help="HUD taskset name or id")
    result.add_argument("--arm", choices=("both", "hud", "mote"), default="both")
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
    if not args.stand_in and not os.getenv("HUD_API_KEY"):
        raise ValueError("Set HUD_API_KEY: HUD hosts the taskset and its browser")
    directory = args.output_dir.resolve() / str(uuid4())
    # HUD reads its settings on import, so its uploads are switched off first.
    await configure_local_hud(directory / "hud-traces")
    from hud import Taskset
    from hud.runtime import HUDRuntime, LocalRuntime

    if args.list_tasks:
        for slug, _ in (await asyncio.to_thread(Taskset.from_api, args.taskset)).items():
            print(slug)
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
    arms = ARMS if args.arm == "both" else (args.arm,)
    engine = create_async_engine(evaluation_url()) if "mote" in arms else None
    pinned = (
        None
        if args.stand_in
        else (await asyncio.to_thread(Taskset.from_api, args.taskset))[args.task]
    )
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / "report.json"
    attempts: list[dict[str, Any]] = []
    report: dict[str, Any] = {
        "status": "running",
        "provenance": provenance(),
        "taskset": "stand-in" if pinned is None else args.taskset,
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
            for number in range(1, args.attempts + 1):
                for arm in arms:
                    task = stand_in_task() if pinned is None else pinned
                    # Task arguments can hold the grader's inputs: keep a hash, not the values.
                    row = json.dumps(
                        task.model_dump(mode="json", exclude_none=True), sort_keys=True
                    )
                    report["task"] = {
                        "slug": task.slug,
                        "environment": task.env,
                        "sha256": hashlib.sha256(row.encode()).hexdigest(),
                    }
                    save_report(path, report)
                    print(f"Starting {arm} attempt {number}", flush=True)
                    meter = UsageMeter(price, budget)
                    folder = directory / f"{arm}-{number}"
                    folder.mkdir(mode=0o700)
                    agent = build_agent(args, arm, client, meter, engine, folder)
                    runtime = (
                        HUDRuntime() if task.environment is None else LocalRuntime(task.environment)
                    )
                    job = await task.run(agent, runtime=runtime)
                    [trace] = job.traces
                    usage = meter.summary()
                    attempts.append(
                        {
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
                        }
                    )
                    save_report(path, report)
                    print(summary_line(attempts[-1]), flush=True)
        report["arms"] = {arm: arm_summary(attempts, arm) for arm in arms}
        report["status"] = "completed"
        return int(any(a["score"] is None or a["status"] != "completed" for a in attempts))
    finally:
        if report["status"] == "running":
            report["status"] = "failed"
        save_report(path, report)
        if engine is not None:
            await engine.dispose()
        print(f"Report: {path}")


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
    }


def summary_line(attempt: dict[str, Any]) -> str:
    score = "none" if attempt["score"] is None else f"{attempt['score']:.3f}"
    cost = attempt["model_usage"]["cost_usd"]
    return (
        f"{attempt['arm']} attempt {attempt['attempt']}: score={score}, "
        f"{attempt['stop_reason'] or attempt['status']}, turns={attempt['turns']}, "
        f"{attempt['agent_seconds']}s, cost={'unknown' if cost is None else f'${cost:.4f}'}"
    )


def main() -> None:
    try:
        raise SystemExit(asyncio.run(execute(parser().parse_args())))
    except (KeyError, ValueError) as error:
        raise SystemExit(str(error)) from error
