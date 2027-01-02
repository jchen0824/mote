#!/usr/bin/env python3
"""Drive Mote's installed scenario CLIs and inspect their published evidence."""

import argparse
import json
import os
import shlex
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]


def require(condition, message):
    if not condition:
        raise SystemExit(message)


def verify(report, mode, actor):
    result = report["result"]
    metrics = result["metrics"]
    require(report["actor"] == actor, "unexpected actor")
    require(bool(report["model"]) == (actor == "sandbox"), "unexpected model metadata")
    require(report["backend"] == "hud" and report["status"] == "completed", "incomplete HUD run")
    require(report["seed"] == 0 and result["wakes"], "missing seed-0 wake evidence")
    reward = int(mode != "reset")
    if mode in ("persistent", "reset"):
        require(report["memory_mode"] == mode, "incorrect memory mode")
        wakes = result["wakes"]
        require([w["index"] for w in wakes] == list(range(4)), "missing or reordered wakes")
        for index, key in ((1, "initial"), (3, "revised")):
            wanted = report["expected"][key] if mode == "persistent" else []
            require(
                wakes[index]["headings"] == wanted,
                f"{mode}: {key} recall returned {wakes[index]['headings']!r}, expected {wanted!r}",
            )
        require(metrics["correct_probes"] == 2 * reward, "incorrect probe count")
        evidence = report["workspace_evidence"]
        if actor == "sandbox":
            require([item["wake"] for item in evidence] == list(range(4)), "missing sandbox wakes")
            require(
                all(item["saved_state"] and item["snapshot_sha256"] for item in evidence),
                "missing saved sandbox state or snapshot",
            )
        else:
            require(evidence == [], "unexpected sandbox evidence")
    elif mode == "quiet-week":
        require(not report["ledger"] and metrics["notifications"] == 0, "unexpected quiet action")
    elif mode != "meeting-moved":
        counts = Counter(
            r["action"]["kind"] for r in report["ledger"] if r["outcome"] == "accepted"
        )
        require(counts == ACTIONS[mode], f"{mode}: unexpected actions {dict(counts)}")
        require(metrics["useful_tasks"] == 1, f"{mode}: missed the brief")
    else:
        briefs = [
            r
            for r in report["ledger"]
            if r["outcome"] == "accepted" and r["action"]["kind"] == "prepare_brief"
        ]
        require(len({r["action"]["revision"] for r in briefs}) >= 2, "missing revised brief")
        require(metrics["useful_tasks"] == 1, "missed rescheduled meeting")

    require(metrics["reward"] == report["hud_reward"] == reward, f"{mode}: unexpected reward")


# Accepted actions each decision scenario calls for under the event-driven policy.
ACTIONS = {
    "remembered-headings": {"prepare_brief": 1, "notify": 1},
    "muted-updates": {"prepare_brief": 1},
    "night-move-urgent": {"prepare_brief": 2, "notify": 2},
    "night-move-wait": {"prepare_brief": 2, "notify": 2},
    "client-meeting": {"ask": 1, "prepare_brief": 1, "notify": 1},
    "project-notes": {"prepare_brief": 1, "notify": 1},
}
SCENARIOS = ("memory", "meeting-moved", "quiet-week", *ACTIONS)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="use the paid sandbox actor")
    parser.add_argument(
        "--scenario",
        choices=(*SCENARIOS, "all"),
        help="select a scenario (default: memory with --live, all with the reference actor)",
    )
    options = parser.parse_args()
    live = options.live
    selected = options.scenario or ("memory" if live else "all")
    scenarios = SCENARIOS if selected == "all" else (selected,)
    actor = "sandbox" if live else "reference"
    parent = ROOT / "eval-results"
    parent.mkdir(exist_ok=True)
    proof = Path(tempfile.mkdtemp(prefix="verify-mote-", dir=parent))
    print(f"Evidence: {proof}", flush=True)
    with tempfile.TemporaryDirectory(prefix="mote-drive-") as tmp:
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("OPENAI_", "HUD_", "DATABASE_", "EVAL_DATABASE_"))
        }
        env.update(HOME=tmp, PYTHON_DOTENV_DISABLED="1", AGENT_DATA_DIR=f"{tmp}/workspace")
        if live:
            env = (
                os.environ.copy()
            )  # The live CLI loads model, database, and Docker connection settings.
        for scenario in scenarios:
            dest = proof / scenario
            dest.mkdir()
            memory = scenario == "memory"
            cli = "personal-agent-memory-eval" if memory else "personal-agent-eval"
            flags = (
                ["--memory", "both"]
                if memory
                else ["--scenario", scenario, "--policy", "event-driven"]
            )
            args = [
                str(ROOT / ".venv/bin" / cli),
                "--backend",
                "hud",
                "--actor",
                actor,
                "--seed",
                "0",
                "--output-dir",
                str(dest),
                *flags,
            ]
            with (dest / "transcript.txt").open("w") as log:
                print(shlex.join(args), file=log, flush=True)
                run = subprocess.run(args, cwd=ROOT, env=env, stdout=log, stderr=subprocess.STDOUT)
                print(f"exit={run.returncode}", file=log)
            require(run.returncode == 0, f"CLI failed; inspect {dest}/transcript.txt")
            paths = list(dest.glob("*/*/report.json"))
            modes = {"persistent", "reset"} if memory else {"event-driven"}
            require(
                len(paths) == len(modes) and {p.parent.name for p in paths} == modes,
                "missing or unexpected reports",
            )
            for path in paths:
                report = json.loads(path.read_text())
                require(
                    report["scenario"] == ("preference-revision" if memory else scenario),
                    "wrong scenario",
                )
                verify(report, path.parent.name if memory else scenario, actor)
                require(
                    any(p.stat().st_size for p in (path.parent / "hud").glob("*.jsonl")),
                    "missing HUD trace",
                )
        if not live:
            require(not Path(env["AGENT_DATA_DIR"]).exists(), "unexpected workspace write")
    print(f"Verified {actor}: {', '.join(scenarios)}")


if __name__ == "__main__":
    main()
