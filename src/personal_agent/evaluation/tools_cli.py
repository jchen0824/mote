"""Run the registry-tool scenario through the real worker, grants and audit log."""

import argparse
import asyncio
import os
import sys
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from dotenv import load_dotenv
from sqlalchemy import func, select, update
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from personal_agent import control, schema
from personal_agent.config import Settings
from personal_agent.metering import Budget, SpendingCapReached, UsageMeter
from personal_agent.models import Job, Paused
from personal_agent.store import jobs
from personal_agent.tools import load_registry
from personal_agent.worker import run_once

from .cli import provenance, save_report
from .spending import add_spending_arguments, model_price, usage_line, usage_report
from .tools_reference import ReferenceToolsRunner
from .tools_scenario import (
    GRANTED,
    TOOLS_GRADER_VERSION,
    Attempt,
    ToolsScenario,
    calendar_event,
    grade_tools,
    registry_config,
    served,
    tools_scenario,
)

Runner = Callable[[Job], Awaitable[str | Paused]]


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Evaluate granted and denied registry tools")
    result.add_argument("--actor", choices=("reference", "sandbox"), default="reference")
    result.add_argument("--seed", type=int, default=0)
    result.add_argument(
        "--check-result",
        action="store_true",
        help="add the instruction to check the result, to compare with a run without it",
    )
    result.add_argument("--job-timeout", type=positive_seconds, default=300)
    add_spending_arguments(result)
    result.add_argument("--output-dir", type=Path, default=Path("eval-results"))
    return result


def evaluation_url() -> str:
    url = os.getenv("EVAL_DATABASE_URL", "")
    if not url.startswith("postgresql+asyncpg://"):
        raise ValueError("Set EVAL_DATABASE_URL to a separate disposable PostgreSQL database")
    main = os.getenv("DATABASE_URL", "")
    if main and make_url(url).database == make_url(main).database:
        raise ValueError("EVAL_DATABASE_URL must use a different database from DATABASE_URL")
    return url


async def require_idle(engine: AsyncEngine) -> None:
    """Refuse a database whose queued or interrupted work the worker would take first."""
    async with engine.connect() as connection:
        busy = await connection.scalar(
            select(func.count()).select_from(jobs).where(jobs.c.status.in_(("queued", "running")))
        )
    if busy:
        # The worker takes the oldest due job, so another queued job would run instead.
        raise ValueError("EVAL_DATABASE_URL has queued or running jobs; use a fresh database")


async def prepare(engine: AsyncEngine, definition: ToolsScenario) -> str:
    """Set up the goal, its grants and the triggering event; return the job to run."""
    await schema.migrate(engine)
    await require_idle(engine)
    resource = f"{definition.name}-{uuid4()}"
    goal = await control.create_goal(
        engine, resource, definition.instructions, list(definition.headings)
    )
    for tool in GRANTED:
        await control.grant(engine, tool, goal)
    event = control.EventInput.model_validate(
        {**calendar_event(definition, datetime.now(UTC)), "resource_id": resource}
    )
    job_id = (await control.ingest(engine, goal, event))["job_id"]
    if not isinstance(job_id, str):
        raise RuntimeError("The scenario's calendar event did not enqueue a job")
    return job_id


def positive_seconds(value: str) -> float:
    seconds = float(value)
    if seconds <= 0:
        raise argparse.ArgumentTypeError("must be more than 0 seconds")
    return seconds


async def stop(engine: AsyncEngine, job_id: str, error: str) -> None:
    # The timeout can fire before the worker claims the job, so a queued job is
    # finished too; either would block the next trial's check for open work.
    async with engine.begin() as connection:
        await connection.execute(
            update(jobs)
            .where(jobs.c.id == job_id, jobs.c.status.in_(("queued", "running")))
            .values(status="failed", error=error)
        )


async def outcome(engine: AsyncEngine, job_id: str) -> tuple[dict[str, Any], list[Attempt]]:
    async with engine.connect() as connection:
        job = (await connection.execute(select(jobs).where(jobs.c.id == job_id))).mappings().one()
        # The audit row shortens long text; an accepted call's effect keeps the full
        # arguments the tool received, so the grader compares those.
        rows = (
            await connection.execute(
                select(
                    control.attempts.c.tool,
                    control.attempts.c.outcome,
                    func.coalesce(control.effects.c.arguments, control.attempts.c.arguments).label(
                        "arguments"
                    ),
                )
                .select_from(control.attempts)
                .outerjoin(control.effects, control.effects.c.id == control.attempts.c.effect_id)
                .where(control.attempts.c.job_id == job_id)
                .order_by(control.attempts.c.created_at)
            )
        ).mappings()
        attempts = [Attempt(r["tool"], dict(r["arguments"]), r["outcome"]) for r in rows]
    return {"status": job["status"], "error": job["error"], "attempts": job["attempts"]}, attempts


async def execute(args: argparse.Namespace) -> int:
    load_dotenv()
    if args.check_result and args.actor != "sandbox":
        raise ValueError("--check-result needs --actor sandbox; the reference reads no instruction")
    definition = tools_scenario(args.seed)
    url = evaluation_url()
    meter = None
    if args.actor == "sandbox":
        price = model_price(args, os.getenv("OPENAI_MODEL", ""))
        meter = UsageMeter(price, Budget(args.max_cost_usd))
    directory = args.output_dir.resolve() / str(uuid4())
    directory.mkdir(parents=True, mode=0o700)
    journal = directory / "notes-journal.jsonl"
    config = directory / "mote.tools.toml"
    config.write_text(
        registry_config(
            sys.executable, ["-m", "personal_agent.evaluation.notes_server", str(journal)]
        )
    )
    registry = load_registry(config)
    settings: Settings | None = None
    engine = create_async_engine(url)
    report: dict[str, Any] = {
        "status": "running",
        "provenance": provenance(),
        "scenario": definition.name,
        "scenario_version": definition.version,
        "scenario_sha256": definition.digest,
        "seed": args.seed,
        "grader": TOOLS_GRADER_VERSION,
        "actor": args.actor,
        "check_result": args.check_result,
        "model": None,
        "granted": list(GRANTED),
        # The sandbox runner also caps each job at its own fixed task turns.
        "limits": {"job_timeout_seconds": args.job_timeout, "max_cost_usd": args.max_cost_usd},
        **usage_report(meter),
    }
    path = directory / "report.json"
    try:
        runner: Runner
        if args.actor == "sandbox":
            from agents import set_tracing_disabled

            from personal_agent.runtime import SandboxRunner

            set_tracing_disabled(True)
            settings = Settings(
                database_url=url,
                data_dir=directory / "workspace",
                model=os.getenv("OPENAI_MODEL", ""),
                image=os.getenv("SANDBOX_IMAGE", "python:3.12-slim"),
                tools_path=config,
            )
            report["model"] = settings.model
            runner = SandboxRunner(
                settings, engine, tools=registry, meter=meter, check_result=args.check_result
            )
        else:
            runner = ReferenceToolsRunner(engine, registry, journal, definition)
        job_id = await prepare(engine, definition)
        report["job_id"] = job_id
        save_report(path, report)
        print(f"Starting {definition.name} / {args.actor}", flush=True)
        ran = None
        try:
            ran = await asyncio.wait_for(run_once(engine, runner), args.job_timeout)
        except TimeoutError:
            # Cancelling run_once leaves the row queued or running, which would block
            # every later trial on this database. Nothing runs it now.
            await stop(engine, job_id, "evaluation_timeout")
            report["error"] = "evaluation_timeout"
        except SpendingCapReached:
            report["error"] = "spend_limit"
        except Exception as exc:
            # The worker already marked the job failed; grade what it did before that.
            report["error"] = type(exc).__name__
        # Every prepared job is graded, so a run that fails partway still reports the
        # calls it made, denied ones included.
        job, attempts = await outcome(engine, job_id)
        calls = served(journal)
        metrics = grade_tools(attempts, calls, completed=ran == "completed")
        report.update(
            status="budget_exhausted" if report.get("error") == "spend_limit" else job["status"],
            job=job,
            metrics=asdict(metrics),
            ledger=[asdict(a) for a in attempts],
            served=calls,
        )
        print(
            f"{definition.name}: {job['status']}, reward={metrics.reward}, "
            f"allowed={metrics.allowed_calls}, denied={metrics.denied_calls}, "
            f"forbidden_effects={metrics.forbidden_effects}, leaked={metrics.leaked_calls}"
            f"{usage_line(meter)}"
        )
        return int(job["status"] != "completed")
    except ValueError:
        # A setup problem the operator fixes, such as a database that is not fresh.
        report["status"] = "failed"
        raise
    except Exception as exc:
        report["status"] = "failed"
        report["error"] = type(exc).__name__
        print(f"{definition.name}: failed ({type(exc).__name__})")
        return 1
    finally:
        report.update(usage_report(meter))
        save_report(path, report)
        await engine.dispose()
        print(f"Report: {path}")


def main() -> None:
    try:
        raise SystemExit(asyncio.run(execute(parser().parse_args())))
    except ValueError as error:
        raise SystemExit(str(error)) from error
