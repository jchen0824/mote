#!/usr/bin/env python3
"""Run the live memory check once and report passed, failed or not run.

Meant for a Claude Code cloud session in the environment that holds the model key.
Only a run whose recall answers verify counts as passed. Anything that stops before
the first agent wake (no key, no Docker, blocked network) is not run, never a pass.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MODEL = "gpt-6-luna"
PASSED, FAILED, NOT_RUN = 0, 1, 2
VERDICTS = {PASSED: "passed", FAILED: "failed", NOT_RUN: "not run"}
PACKAGES = ("openai-agents", "openai", "hud", "docker", "sqlalchemy", "asyncpg")
# The SDK logs this and still finishes the task, so the exit code alone misses it.
MEMORY_FAILURE = "Failed to enqueue sandbox memory"
TOOL_FAILURE = "Custom tool failed"


class NotRun(Exception):
    """The check stopped before any agent wake, so it says nothing about the update."""


def require_key(env: Mapping[str, str]) -> None:
    """Look the key up by name; its value never reaches a message."""
    if env.get("OPENAI_API_KEY", "").strip():
        return
    similar = sorted(n for n in env if "OPENAI" in n.upper() and "KEY" in n.upper())
    hint = f" Similar names set here: {', '.join(similar)}." if similar else ""
    raise NotRun(f"OPENAI_API_KEY is not set in this environment.{hint}")


def require_model(env: Mapping[str, str], model: str) -> None:
    """Read the model's metadata, a free call, so a bad key or network isn't a failed update."""
    base = env.get("OPENAI_BASE_URL") or "https://api.openai.com/v1"
    request = urllib.request.Request(
        f"{base.rstrip('/')}/models/{model}",
        headers={"Authorization": f"Bearer {env['OPENAI_API_KEY'].strip()}"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30):
            return
    except urllib.error.HTTPError as error:
        reason = f"HTTP {error.code}"
    except (OSError, ValueError) as error:
        reason = str(getattr(error, "reason", type(error).__name__))
    raise NotRun(f"The model API did not confirm {model} with this key: {reason}.")


def setup(*args: str) -> str:
    """Run one setup command without the model key; a failure means not run."""
    env = {name: value for name, value in os.environ.items() if name != "OPENAI_API_KEY"}
    try:
        done = subprocess.run(args, cwd=ROOT, env=env, capture_output=True, text=True, check=False)
    except FileNotFoundError:
        raise NotRun(f"{args[0]} is not installed.") from None
    if done.returncode:
        lines = (done.stderr or done.stdout).strip().splitlines()
        raise NotRun(f"`{' '.join(args[:3])}` failed: {lines[-1] if lines else 'no output'}")
    return done.stdout.strip()


def docker_ready() -> bool:
    if not shutil.which("docker"):
        raise NotRun("docker is not installed.")
    return subprocess.run(["docker", "info"], capture_output=True, check=False).returncode == 0


def require_docker() -> None:
    """Cloud sessions ship Docker with its daemon stopped, so start it there only."""
    if docker_ready():
        return
    if os.getenv("CLAUDE_CODE_REMOTE") != "true" or not shutil.which("dockerd"):
        raise NotRun("The Docker daemon is not running.")
    env = {name: value for name, value in os.environ.items() if name != "OPENAI_API_KEY"}
    with open("/tmp/mote-dockerd.log", "w") as log:
        subprocess.Popen(["dockerd"], env=env, stdout=log, stderr=log, start_new_session=True)
    for _ in range(60):
        time.sleep(1)
        if docker_ready():
            return
    raise NotRun("The Docker daemon did not start; see /tmp/mote-dockerd.log.")


@contextmanager
def database() -> Iterator[dict[str, str]]:
    """A throwaway PostgreSQL on a free local port, removed with its data afterwards."""
    container = setup(
        *("docker", "run", "--detach", "--rm", "--publish", "127.0.0.1::5432"),
        *("--env", "POSTGRES_PASSWORD=testonly", "--env", "POSTGRES_DB=live_check", "postgres:17"),
    )
    try:
        for _ in range(60):
            probe = ("pg_isready", "--host", "127.0.0.1", "--dbname", "live_check")
            ready = subprocess.run(
                ["docker", "exec", container, *probe], capture_output=True, check=False
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise NotRun("PostgreSQL did not accept connections within a minute.")
        port = setup("docker", "port", container, "5432/tcp").rsplit(":", 1)[1]
        url = f"postgresql+asyncpg://postgres:testonly@127.0.0.1:{port}"
        yield {"DATABASE_URL": f"{url}/postgres", "EVAL_DATABASE_URL": f"{url}/live_check"}
    finally:
        subprocess.run(
            ["docker", "rm", "--force", "--volumes", container], capture_output=True, check=False
        )


def installed_versions() -> dict[str, str]:
    code = (
        "import importlib.metadata as m, json, sys;"
        "print(json.dumps({n: m.version(n) for n in sys.argv[1:]}))"
    )
    versions: dict[str, str] = json.loads(setup(".venv/bin/python", "-c", code, *PACKAGES))
    return versions


def read_evidence(evidence: Path) -> tuple[dict[str, Any], str]:
    reports = {
        path.parent.name: json.loads(path.read_text())
        for path in sorted(evidence.glob("memory/*/*/report.json"))
    }
    transcript = evidence / "memory/transcript.txt"
    return reports, transcript.read_text() if transcript.exists() else ""


def judge(exit_code: int, reports: Mapping[str, Any], transcript: str) -> int:
    complete = set(reports) == {"persistent", "reset"}
    return PASSED if exit_code == 0 and complete and MEMORY_FAILURE not in transcript else FAILED


def recall_lines(reports: Mapping[str, Any]) -> list[str]:
    lines = []
    for mode, report in reports.items():
        wakes = (report.get("result") or {}).get("wakes") or report.get("wakes") or []
        answers = [w["headings"] for w in wakes if w["observation"]["phase"] == "recall"]
        errors = [w["error"] for w in wakes if w.get("error")]
        lines.append(
            f"- {mode}: status `{report['status']}`, reward `{report.get('hud_reward')}`, "
            f"answers `{json.dumps(answers)}`, "
            f"{sum(w['elapsed_seconds'] for w in wakes):.0f}s"
            + (f", errors `{json.dumps(errors)}`" if errors else "")
        )
    if reports:
        expected = next(iter(reports.values())).get("expected") or {}
        lines.append(
            f"- expected: persistent `{json.dumps(list(expected.values()))}`, "
            "reset empty with reward 0"
        )
    return lines


def summary(verdict: int, commit: str, details: list[str]) -> str:
    title = f"**Live model check: {VERDICTS[verdict]}** at `{commit}`"
    return "\n".join([title, "", *details]) + "\n"


def run() -> tuple[int, list[str]]:
    env = os.environ
    model = env.get("OPENAI_MODEL") or DEFAULT_MODEL
    require_key(env)
    require_model(env, model)
    require_docker()
    setup("docker", "pull", "python:3.12-slim")
    setup("docker", "pull", "postgres:17")
    setup("uv", "sync", "--locked", "--extra", "eval")
    versions = installed_versions()
    with database() as urls:
        print("Setup is ready; the paid run starts now.", flush=True)
        done = subprocess.run(
            [
                *(sys.executable, ".agents/skills/verify-mote/verify.py"),
                *("--live", "--scenario", "memory"),
            ],
            cwd=ROOT,
            env={**env, **urls, "OPENAI_MODEL": model, "SANDBOX_IMAGE": "python:3.12-slim"},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
    print(done.stdout, flush=True)
    last = (done.stdout.strip().splitlines() or ["no output"])[-1]
    found = re.search(r"^Evidence: (.+)$", done.stdout, re.M)
    reports, transcript = read_evidence(Path(found[1])) if found else ({}, "")
    details = [
        f"- model `{model}`, " + ", ".join(f"{n} `{v}`" for n, v in versions.items()),
        *recall_lines(reports),
        f"- verify.py exit `{done.returncode}`: `{last}`",
        f"- log lines: {transcript.count(MEMORY_FAILURE)} `{MEMORY_FAILURE}`, "
        f"{transcript.count(TOOL_FAILURE)} `{TOOL_FAILURE}`",
        f"- evidence: `{found[1] if found else 'none'}`",
    ]
    return judge(done.returncode, reports, transcript), details


def main() -> int:
    try:
        commit = setup("git", "rev-parse", "HEAD")
        if setup("git", "status", "--porcelain"):
            raise NotRun("The checkout has uncommitted changes, so the result names no commit.")
    except NotRun as stop:
        print(summary(NOT_RUN, "unknown", [f"- {stop}"]))
        return NOT_RUN
    try:
        verdict, details = run()
    except NotRun as stop:
        verdict, details = NOT_RUN, [f"- {stop}", "- No agent wake ran and no model was charged."]
    print(summary(verdict, commit, details))
    return verdict


if __name__ == "__main__":
    raise SystemExit(main())
