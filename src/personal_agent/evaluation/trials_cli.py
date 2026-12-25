"""Repeat the proactive episodes across seeds and compare the wake policies in one report."""

import argparse
import asyncio
import json
from collections.abc import Sequence
from dataclasses import asdict
from pathlib import Path
from typing import Any
from uuid import uuid4

from .cli import POLICIES, SCENARIOS, live_settings, provenance, run_trial, save_report
from .episode import Limits
from .grading import GRADER_VERSION
from .sandbox_actor import ACTOR_PROMPT_VERSION
from .trials import Trial, plan, planned_wakes, render, summarize
from .world import SCENARIO_VERSION, scenario


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Run repeated wake-policy trials")
    result.add_argument("--actor", choices=("reference", "sandbox"), default="reference")
    result.add_argument("--backend", choices=("local", "hud"), default="local")
    result.add_argument("--scenario", choices=("all", *SCENARIOS), default="all")
    result.add_argument("--policy", choices=("all", *POLICIES), default="all")
    result.add_argument(
        "--trials", type=int, default=2, help="trials per policy and scenario, using seeds 0 to N-1"
    )
    result.add_argument("--max-wakes", type=int, default=8)
    result.add_argument("--max-actions", type=int, default=24)
    result.add_argument("--wake-timeout", type=float, default=180)
    result.add_argument("--output-dir", type=Path, default=Path("eval-results"))
    result.add_argument(
        "--resume", type=Path, metavar="RUN_DIR", help="continue or extend an earlier run"
    )
    result.add_argument(
        "--dry-run", action="store_true", help="print the planned trials and wakes, run nothing"
    )
    result.add_argument(
        "--allow-live-wakes",
        type=int,
        default=0,
        metavar="N",
        help="the most paid wakes this command may start; required with --actor sandbox",
    )
    result.add_argument(
        "--max-failures",
        type=int,
        default=3,
        metavar="N",
        help="stop after this many trials in a row do not complete",
    )
    return result


def load(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    loaded: dict[str, Any] = json.loads(path.read_text())
    return loaded


def finished_reports(root: Path, trials: Sequence[Trial]) -> dict[Trial, dict[str, Any]]:
    """Reports of trials that reached an end, whatever it was. A failure is a result."""
    found = {}
    for trial in trials:
        report = load(root / trial.path / "report.json")
        if report is not None and report["status"] != "running":
            found[trial] = report
    return found


def check_same_run(saved: dict[str, Any], current: dict[str, Any]) -> None:
    """Refuse to pool trials that did not measure the same thing."""

    def comparable(config: dict[str, Any]) -> dict[str, Any]:
        fields = {k: v for k, v in config.items() if k not in {"trials", "provenance"}}
        # The commit and working tree may move without touching the package itself.
        return fields | {
            k: v for k, v in config["provenance"].items() if k not in {"git_commit", "git_status"}
        }

    before, after = comparable(saved), comparable(current)
    changed = sorted(k for k in before.keys() | after.keys() if before.get(k) != after.get(k))
    if changed:
        raise ValueError(f"Cannot resume: {', '.join(changed)} changed since the run started")


def set_aside_interrupted(directory: Path) -> None:
    """Keep a trial that was killed part way, and free its place for a fresh start."""
    if directory.exists():
        directory.rename(directory.with_name(f"{directory.name}-interrupted-{uuid4().hex[:8]}"))


async def execute(args: argparse.Namespace) -> int:
    limits = Limits(args.max_wakes, args.max_actions, args.wake_timeout)
    if args.max_failures < 1:
        raise ValueError("--max-failures must be at least 1")
    scenarios = SCENARIOS if args.scenario == "all" else (args.scenario,)
    policies = POLICIES if args.policy == "all" else tuple(p for p in POLICIES if p == args.policy)
    trials = plan(scenarios, policies, args.trials)
    done = finished_reports(args.resume, trials) if args.resume else {}
    pending = [trial for trial in trials if trial not in done]
    wakes = planned_wakes(pending, limits.max_wakes)
    print(f"{len(trials)} trials planned, {len(done)} finished, {wakes} wakes to run", flush=True)
    if args.dry_run:
        return 0
    if args.actor == "sandbox" and wakes > args.allow_live_wakes:
        raise ValueError(
            f"This would make paid model calls in {wakes} wakes. "
            f"Pass --allow-live-wakes {wakes} once the spend is approved"
        )
    settings = live_settings() if args.actor == "sandbox" else None
    if settings and not settings.model:
        raise ValueError("Set OPENAI_MODEL before running live trials")
    config: dict[str, Any] = {
        "provenance": provenance(),
        "actor": args.actor,
        "model": settings.model if settings else None,
        "sandbox_image": settings.image if settings else None,
        "backend": args.backend,
        "scenarios": list(scenarios),
        "scenario_version": SCENARIO_VERSION,
        "policies": list(policies),
        "grader": GRADER_VERSION,
        "actor_prompt": ACTOR_PROMPT_VERSION,
        "limits": asdict(limits),
        "trials": args.trials,
    }
    if args.resume:
        root = args.resume.resolve()
        saved = load(root / "run.json")
        if saved is None:
            raise ValueError(f"Cannot resume: {root} has no run.json")
        check_same_run(saved, config)
        if args.trials < saved["trials"]:
            raise ValueError(f"Cannot resume with fewer than the original {saved['trials']} trials")
    else:
        root = args.output_dir.resolve() / f"trials-{uuid4()}"
        root.mkdir(parents=True, mode=0o700)
    save_report(root / "run.json", config)

    def save_summary() -> str:
        summary = summarize([done[trial] for trial in trials if trial in done], trials)
        save_report(root / "summary.json", {"config": config, **summary})
        text = render(summary, config)
        path = root / "summary.md"
        path.write_text(text)
        path.chmod(0o600)
        return text

    failures = 0
    stopped = False
    for trial in pending:
        directory = root / trial.path
        set_aside_interrupted(directory)
        print(f"[{len(done) + 1}/{len(trials)}] {trial.path}", flush=True)
        done[trial] = await run_trial(
            directory,
            scenario(trial.seed, trial.scenario),
            trial.policy,
            limits=limits,
            backend=args.backend,
            settings=settings,
            meta=config["provenance"],
        )
        # Saved after every trial, so an interrupted run still has a readable report.
        save_summary()
        failures = 0 if done[trial]["status"] == "completed" else failures + 1
        if failures == args.max_failures:
            stopped = len(done) < len(trials)
            break
    print(save_summary())
    if stopped:
        print(f"Stopped after {failures} trials in a row did not complete")
    print(f"Reports: {root}")
    # As in the single-episode CLI, the exit code reports completion and not the score.
    complete = len(done) == len(trials) and all(r["status"] == "completed" for r in done.values())
    return int(not complete)


def main() -> None:
    try:
        raise SystemExit(asyncio.run(execute(parser().parse_args())))
    except ValueError as error:
        raise SystemExit(str(error)) from error
