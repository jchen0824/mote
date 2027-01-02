import argparse
import asyncio
import getpass
import json
import re
import sys
from argparse import Namespace
from collections.abc import Iterator, Mapping
from dataclasses import asdict
from datetime import UTC, datetime
from difflib import unified_diff
from functools import partial
from pathlib import Path
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from . import connectors, control, plugins
from .config import Settings
from .runtime import SandboxRunner, check_connector, login, revoke, sign_in_state
from .schema import migrate
from .store import enqueue, list_jobs, record_answer, retry
from .tools import (
    PROPOSE_SKILL,
    ToolConfigError,
    load_registry,
    merge_registries,
    read_connector,
)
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
    connector = commands.add_parser(
        "connector", help="Manage connectors: MCP servers the agent can use"
    ).add_subparsers(dest="action", required=True)
    connector.add_parser(
        "add", help="Save a connector from a TOML file; it stays off until enabled"
    ).add_argument("file", type=Path)
    connector.add_parser("list", help="Show every connector and its settings")
    enable = connector.add_parser(
        "enable", help="Check a connector, then offer its tools from the next job on"
    )
    enable.add_argument("name")
    enable.add_argument(
        "--accept",
        metavar="CHANGE_ID",
        help="Accept the changed tool definitions that `connector check` showed with this id",
    )
    sign_in = connector.add_parser(
        "login", help="Sign in to a connector's server with a browser and save the tokens"
    )
    sign_in.add_argument("name")
    sign_in.add_argument(
        "--no-browser",
        action="store_true",
        help="Print the address to open elsewhere, and paste the resulting address back",
    )
    for action, purpose in (
        ("check", "Start the server once and compare its tools with the settings"),
        ("disable", "Stop offering a connector's tools from the next job on"),
        ("remove", "Delete a connector, its credentials and every grant for its tools"),
        ("set-token", "Save or replace a connector's token, asked for or read from stdin"),
        ("logout", "Delete a connector's saved credentials and keep the connector"),
    ):
        connector.add_parser(action, help=purpose).add_argument("name")
    plugin = commands.add_parser(
        "plugin", help="Manage plugins: folders of skills the agent can use"
    ).add_subparsers(dest="action", required=True)
    plugin.add_parser(
        "add", help="Save a plugin or skill folder; it stays off until enabled"
    ).add_argument("folder", type=Path)
    plugin.add_parser("list", help="Show every plugin and its skills")
    for action, purpose in (
        ("enable", "Offer a plugin's skills from the next job on"),
        ("disable", "Stop offering a plugin's skills from the next job on"),
    ):
        plugin.add_parser(action, help=purpose).add_argument("name")
    for action, purpose in (
        ("show", "Print the files of a plugin or skill, to read it before enabling it"),
        ("remove", "Delete a plugin and its skills, or one version of a skill"),
    ):
        command = plugin.add_parser(action, help=purpose)
        command.add_argument("name")
        command.add_argument("--version", type=int, help="Only this version of the skill")
    for action, purpose in (
        ("diff", "Show what a version of a skill changes in the one in use"),
        ("use", "Switch a skill to another version, newer or older, from the next job on"),
    ):
        command = plugin.add_parser(action, help=purpose)
        command.add_argument("name")
        command.add_argument("version", type=int)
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


def read_token() -> str:
    """Take a token from a hidden prompt or a pipe, never from an argument others can see."""
    token = getpass.getpass("Token: ") if sys.stdin.isatty() else sys.stdin.read()
    token = token.strip()
    if not re.fullmatch(r"[\x21-\x7e]+", token):
        raise ValueError("The token is empty or has a character that a header cannot hold")
    return token


async def manage_connector(engine: AsyncEngine, settings: Settings, args: Namespace) -> object:
    """Run one `connector` command and return what to print."""
    if args.action == "add":
        config = read_connector(args.file)
        # The file named by MOTE_TOOLS and the other connectors share one set of names.
        return await connectors.add(engine, config, load_registry(settings.tools_path))
    if args.action == "list":
        rows = await connectors.listing(engine)
        for row in rows:
            registry = await connectors.registry_of(engine, str(row["name"]))
            row["sign_in"] = await sign_in_state(registry)
        return rows
    if args.action == "disable":
        await connectors.disable(engine, args.name)
        return {"connector": args.name, "enabled": False}
    if args.action == "remove":
        revoked = await connectors.remove(engine, args.name)
        return {"connector": args.name, "removed": True, "grants_revoked": revoked}
    if args.action == "set-token":
        await connectors.set_token(engine, args.name, read_token())
        return {"connector": args.name, "token_saved": True}
    if args.action == "login":
        await login(await connectors.registry_of(engine, args.name), not args.no_browser)
        return {
            "connector": args.name,
            "signed_in": True,
            "note": "Grants for this connector's tools act on the account you signed in with",
        }
    if args.action == "logout":
        revoked_by_provider = await revoke(await connectors.registry_of(engine, args.name))
        deleted = await connectors.logout(engine, args.name)
        return {
            "connector": args.name,
            "credentials_deleted": deleted,
            "revoked": revoked_by_provider,
        }
    report, definitions = await check_connector(await connectors.registry_of(engine, args.name))
    if args.action == "enable":
        if report["missing"]:
            raise ToolConfigError(
                f"connector {args.name!r}: the server does not offer {report['missing']}"
            )
        if report["changed"] and args.accept != report["change_id"]:
            raise ToolConfigError(
                f"connector {args.name!r}: the server changed how it defines its tools. Review "
                f"`changed` in `connector check {args.name}`, then pass its change_id to "
                f"`connector enable {args.name} --accept`"
            )
        await connectors.enable(engine, args.name, definitions)
        report["enabled"] = True
    return report


def spelled_out(text: str, keep: str = "") -> str:
    """Text for a terminal, with every character that would not show, or would redraw it, named."""
    return "".join(
        char if char.isprintable() or char in keep else ascii(char)[1:-1] for char in text
    )


def readable(content: bytes) -> str:
    try:
        text = content.decode()
    except UnicodeDecodeError:
        return f"({len(content)} bytes, not text)"
    return spelled_out(text, keep="\n\t")


def differences(before: Mapping[str, bytes], after: Mapping[str, bytes]) -> Iterator[str]:
    """What changed between two versions of a skill, file by file, for a terminal."""
    for path in [*before, *(path for path in after if path not in before)]:
        old, new = before.get(path), after.get(path)
        if old == new:
            continue
        change = "added" if old is None else "removed" if new is None else "changed"
        yield f"===== {spelled_out(path)} ({change}) ====="
        try:
            # Compared before anything is spelled out, so no change can look like none.
            was, now = ((content or b"").decode().split("\n") for content in (old, new))
        except UnicodeDecodeError:
            yield f"(not text: {len(old or b'')} bytes before, {len(new or b'')} after)"
            continue
        # The first two lines of a unified diff name the files, as the line above already does.
        for line in list(unified_diff(was, now, lineterm=""))[2:]:
            yield spelled_out(line, keep="\t")


async def manage_plugin(engine: AsyncEngine, args: Namespace) -> object:
    """Run one `plugin` command and return what to print."""
    if args.action == "add":
        return await plugins.add(engine, plugins.read_plugin(args.folder))
    if args.action == "list":
        return await plugins.listing(engine)
    if args.action == "remove":
        if args.version is not None:
            await plugins.remove_version(engine, args.name, args.version)
            return {"skill": args.name, "version": args.version, "removed": True}
        await plugins.remove(engine, args.name)
        return {"plugin": args.name, "removed": True}
    if args.action == "use":
        on = await plugins.use(engine, args.name, args.version)
        return {"skill": args.name, "using": args.version, "enabled": on}
    enabled = args.action == "enable"
    using = await plugins.set_enabled(engine, args.name, enabled)
    return {"plugin": args.name, "enabled": enabled, "using": using}


async def ended_sign_ins(engine: AsyncEngine) -> list[str]:
    """Name the enabled connectors that jobs run without until the operator signs in again."""
    ended = []
    for row in await connectors.listing(engine):
        name = str(row["name"])
        if row["enabled"] and (
            await sign_in_state(await connectors.registry_of(engine, name)) == "ended"
        ):
            ended.append(name)
    return ended


async def offer_sign_in(engine: AsyncEngine) -> None:
    """Tell the operator about each ended sign-in, and in a terminal offer to renew it now.

    This only helps the command it is part of, so a problem here is shown and never stops it.
    All of it goes to stderr, because stdout is that command's own output.
    """
    # A script or a pipe gets the notice, not a question that nobody would answer.
    can_ask = all(stream.isatty() for stream in (sys.stdin, sys.stdout, sys.stderr))
    try:
        for name in await ended_sign_ins(engine):
            command = f"`personal-agent connector login {name}`"
            print(
                f"Your sign-in to {name!r} has ended, so tasks run without its tools.",
                file=sys.stderr,
            )
            if can_ask:
                print("Sign in now? [y/N] ", end="", file=sys.stderr, flush=True)
                if sys.stdin.readline().strip().lower() in ("y", "yes"):
                    await login(await connectors.registry_of(engine, name))
                    print(f"Signed in to {name!r}.", file=sys.stderr)
                    continue
            print(f"To sign in again, run {command}", file=sys.stderr)
    except ValueError as error:
        print(error, file=sys.stderr)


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
            everything = merge_registries(
                [load_registry(settings.tools_path), await connectors.load(engine, enabled=None)]
            )
            registered = {spec.name for spec in everything.specs} | {PROPOSE_SKILL.name}
            if args.tool not in registered:
                raise ValueError(
                    f"Unknown tool {args.tool!r}; registered tools: {sorted(registered)}"
                )
            grant_id = await control.grant(
                engine, args.tool, None if args.every_goal else args.goal_id
            )
            print(json.dumps({"grant_id": grant_id, "tool": args.tool}))
        elif args.command == "connector":
            print(json.dumps(await manage_connector(engine, settings, args), default=str, indent=2))
        elif args.command == "plugin" and args.action == "show":
            for path, content in (await plugins.show(engine, args.name, args.version)).items():
                print(f"===== {spelled_out(path)} =====\n{readable(content)}")
        elif args.command == "plugin" and args.action == "diff":
            # The name with its plugin's, because a plugin's name alone stands for all its skills.
            skill = ":".join(plugins.skill_named(args.name))
            current = await plugins.show(engine, skill)
            for line in differences(current, await plugins.show(engine, skill, args.version)):
                print(line)
        elif args.command == "plugin":
            print(json.dumps(await manage_plugin(engine, args), default=str, indent=2))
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
            # Before saving the task, so that it can already use a renewed sign-in.
            await offer_sign_in(engine)
            due_at = args.at or datetime.now(UTC)
            print(await enqueue(engine, args.prompt, due_at, args.key or str(uuid4())))
        elif args.command == "jobs":
            listed = [asdict(job) for job in await list_jobs(engine)]
            print(json.dumps(listed, default=str, indent=2))
            await offer_sign_in(engine)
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
                connectors=partial(connectors.load, engine),
                skills=plugins.SkillLibrary(engine),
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
