import argparse
import asyncio
import json
from datetime import UTC, datetime
from functools import partial
from uuid import uuid4

from sqlalchemy.ext.asyncio import create_async_engine

from . import control
from .config import Settings
from .runtime import SandboxRunner
from .schema import migrate
from .store import enqueue, list_jobs, record_answer, retry
from .tools import load_registry
from .worker import run_once


def timestamp(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise argparse.ArgumentTypeError(
            "Include a timezone, for example 2026-11-20T09:00:00+08:00"
        )
    return result


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Persistent personal agent")
    commands = result.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Create or upgrade the PostgreSQL schema")
    add = commands.add_parser("enqueue", help="Schedule a task, or make it due now")
    add.add_argument("prompt")
    add.add_argument("--at", type=timestamp)
    add.add_argument("--key", help="Stable request key to deduplicate repeated submissions")
    work = commands.add_parser("work", help="Run due tasks")
    work.add_argument("--once", action="store_true")
    commands.add_parser("jobs", help="Show scheduled tasks and results")
    repeat = commands.add_parser("retry", help="Requeue a failed task")
    repeat.add_argument("job_id")
    goal = commands.add_parser("goal", help="Create a standing goal for a calendar resource")
    goal.add_argument("resource_id")
    goal.add_argument("instructions")
    goal.add_argument("--heading", action="append", required=True, dest="headings")
    goal.add_argument(
        "--notify", action="store_true", help="Allow local notification outbox entries"
    )
    permit = commands.add_parser(
        "grant", help="Allow a registered tool for one goal or for the whole install"
    )
    permit.add_argument("tool")
    scope = permit.add_mutually_exclusive_group(required=True)
    scope.add_argument("--goal", dest="goal_id", help="Allow the tool for this goal only")
    scope.add_argument(
        "--global",
        action="store_true",
        dest="every_goal",
        help="Allow the tool for every goal and every plain task",
    )
    pause = commands.add_parser("pause-goal", help="Disable actions and future wakes for a goal")
    pause.add_argument("goal_id")
    event = commands.add_parser(
        "event", help="Ingest an event JSON file as the trusted local operator"
    )
    event.add_argument("goal_id")
    event.add_argument("file", type=argparse.FileType("r"))
    commands.add_parser(
        "activity", help="Inspect goals, event decisions, effects, attempts, and approvals"
    )
    commands.add_parser("approvals", help="List tool calls waiting for the operator's decision")
    approve = commands.add_parser("approve", help="Allow a paused tool call and resume its job")
    deny = commands.add_parser("deny", help="Refuse a paused tool call and resume its job")
    for command in (approve, deny):
        command.add_argument(
            "approval_id", help="the approval's UUID, as `personal-agent approvals` lists it"
        )
    return result


async def execute(args: argparse.Namespace) -> None:
    settings = Settings.from_env()
    engine = create_async_engine(settings.database_url)
    try:
        if args.command == "init":
            await migrate(engine)
            print("Database initialized")
        elif args.command == "goal":
            print(
                await control.create_goal(
                    engine, args.resource_id, args.instructions, args.headings, args.notify
                )
            )
        elif args.command == "grant":
            registered = {spec.name for spec in load_registry(settings.tools_path).specs}
            if args.tool not in registered:
                raise ValueError(
                    f"Unknown tool {args.tool!r}; registered tools: {sorted(registered)}"
                )
            grant_id = await control.grant(
                engine, args.tool, None if args.every_goal else args.goal_id
            )
            print(json.dumps({"grant_id": grant_id, "tool": args.tool}))
        elif args.command == "pause-goal":
            await control.pause_goal(engine, args.goal_id)
            print("Goal paused")
        elif args.command == "event":
            with args.file:
                event = control.EventInput.model_validate_json(args.file.read())
            print(json.dumps(await control.ingest(engine, args.goal_id, event)))
        elif args.command == "activity":
            print(json.dumps(await control.inspect_state(engine), default=str, indent=2))
        elif args.command == "approvals":
            print(json.dumps(await control.list_approvals(engine), default=str, indent=2))
        elif args.command in ("approve", "deny"):
            decision = await control.decide_approval(
                engine, args.approval_id, args.command == "approve"
            )
            print(json.dumps(decision))
        elif args.command == "enqueue":
            due_at = args.at or datetime.now(UTC)
            print(await enqueue(engine, args.prompt, due_at, args.key or str(uuid4())))
        elif args.command == "jobs":
            print(json.dumps(await list_jobs(engine), default=str, indent=2))
        elif args.command == "retry":
            await retry(engine, args.job_id)
            print("Task queued")
        elif args.command == "work":
            # Load the registry before the loop so a bad config fails at startup.
            runner = SandboxRunner(
                settings,
                engine,
                tools=load_registry(settings.tools_path),
                on_answer=partial(record_answer, engine),
            )
            while True:
                worked = await run_once(engine, runner)
                if args.once:
                    print(
                        {
                            "completed": "Task completed",
                            "waiting_approval": "Task waiting for approval",
                            None: "No task available",
                        }[worked]
                    )
                    break
                if not worked:
                    await asyncio.sleep(5)
    finally:
        await engine.dispose()


def main() -> None:
    args = parser().parse_args()
    try:
        asyncio.run(execute(args))
    except KeyboardInterrupt:
        print("Worker stopped")
    except ValueError as error:
        raise SystemExit(str(error)) from error
