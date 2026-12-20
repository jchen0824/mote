"""Check Mote's approval flow with TLC.

Reads the guards that ApprovalFlow.tla models out of the current source, writes a TLC
config with them, and runs TLC. A guard that is missing from the code reaches the model
as FALSE, so removing a check in the code shows up here as a counterexample.

    uv run python formal/approval-flow/check.py            # the real check
    uv run python formal/approval-flow/check.py --probe reused-call-ids
    uv run python formal/approval-flow/check.py --probe database-check-alone

Exit 0: every property holds. Exit 1: TLC found a violation (trace printed).
Exit 2: the model no longer matches the code (a covered function is gone or moved),
or the tool could not run. Exit 2 is a modelling problem, not a finding.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
PACKAGE = REPO / "src" / "personal_agent"

TLA_VERSION = "v1.7.4"
TLA_URL = f"https://github.com/tlaplus/tlaplus/releases/download/{TLA_VERSION}/tla2tools.jar"
TLA_SHA256 = "936a262061c914694dfd669a543be24573c45d5aa0ff20a8b96b23d01e050e88"
TLA_CACHE = Path.home() / ".cache" / "mote-formal" / f"tla2tools-{TLA_VERSION}.jar"

# The commit at which ApprovalFlow.tla was last confirmed to describe these files.
SYNC_COMMIT = "879c6f5"
COVERED_FILES = (
    "src/personal_agent/control.py",
    "src/personal_agent/worker.py",
    "src/personal_agent/runtime.py",
    "src/personal_agent/store.py",
)


class Drift(Exception):
    """The code no longer has a shape the model can be checked against."""


def _function(path: Path, name: str) -> str:
    tree = ast.parse(path.read_text())
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name:
            segment = ast.get_source_segment(path.read_text(), node)
            assert segment is not None
            return segment
    raise Drift(f"{path.relative_to(REPO)}: function {name} not found")


def _squash(text: str) -> str:
    return "".join(text.split())


def _pause_reopens_decided(source: str) -> bool:
    """worker._pause: does the approvals upsert set "decision" on conflict?"""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "on_conflict_do_update"
        ):
            for keyword in node.keywords:
                if keyword.arg == "set_" and isinstance(keyword.value, ast.Dict):
                    keys = [k.value for k in keyword.value.keys if isinstance(k, ast.Constant)]
                    if "decision" in keys:
                        return True
    return False


def read_guards() -> dict[str, bool]:
    control = PACKAGE / "control.py"
    decide_approval = _squash(_function(control, "decide_approval"))
    decide = _squash(_function(control, "_decide"))
    decide_plain = _squash(_function(control, "_decide_plain"))
    build_tools = _squash(_function(PACKAGE / "runtime.py", "build_tools"))
    run_once = _squash(_function(PACKAGE / "worker.py", "run_once"))
    pause = _function(PACKAGE / "worker.py", "_pause")
    return {
        "GuardDecideChecksPending": 'request["decision"]!="pending"' in decide_approval,
        "GuardDecideChecksWaiting": 'status!="waiting_approval"' in decide_approval,
        "GuardDecideLocksJob": ".where(jobs.c.id==job_id).with_for_update()" in decide_approval,
        # Both _decide paths that run a tool, and the plain-task path.
        "GuardExecChecksApproved": decide.count("await_approved(") >= 2
        and "await_approved(" in decide_plain,
        "GuardExecChecksRunning": 'status!="running"' in decide
        and 'status!="running"' in decide_plain,
        "GuardSdkPausesCall": "replace(tool,needs_approval=True)" in build_tools
        and 'approval.get(tool.name)=="always"' in build_tools,
        "GuardWorkerSkipsWaiting": 'jobs.c.status.in_(["queued","running"])' in run_once,
        "GuardResumeHonorsDecisions": "ifapproved:start.approve(call)else:start.reject(call"
        in _squash((PACKAGE / "runtime.py").read_text()),
        "PauseReopensDecided": _pause_reopens_decided(pause),
    }


PROBES = {
    # Drop the assumption that the model never repeats a call id within a job.
    "reused-call-ids": {"AssumeFreshCallIds": False},
    # Resume runs every saved call, so only the database check in control._approved
    # stands between a denied call and its tool.
    "database-check-alone": {"GuardResumeHonorsDecisions": False},
}


PROPERTIES = (
    "NoToolRunsBeforeItsApproval",
    "AtMostOneDecision",
    "DecidedStaysDecided",
    "PendingCanBeDecided",
)
WITNESSES = ("Witness_NoToolEverRuns", "Witness_NoDenialEverResumes")


def write_config(
    path: Path, constants: dict[str, bool], invariants: tuple[str, ...], temporal: bool
) -> None:
    lines = [
        "SPECIFICATION Spec",
        "CONSTANTS",
        "    Workers = {w1, w2}",
        "    Calls = {c1, c2, c3}",
        "    Args = {a1, a2}",
        "    MaxFaults = 3",
        "    NoWorker = NoWorker",
        *(f"    {name} = {'TRUE' if value else 'FALSE'}" for name, value in constants.items()),
        "INVARIANTS",
        "    TypeOK",
        *(f"    {name}" for name in invariants),
        *(["PROPERTIES", "    EveryPendingGetsDecided"] if temporal else []),
        "CHECK_DEADLOCK TRUE",
    ]
    path.write_text("\n".join(lines) + "\n")


def run_tlc(
    jar: Path,
    constants: dict[str, bool],
    invariants: tuple[str, ...],
    temporal: bool,
    keep: Path | None = None,
) -> str:
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        shutil.copy(HERE / "ApprovalFlow.tla", work)
        write_config(work / "ApprovalFlow.cfg", constants, invariants, temporal)
        run = subprocess.run(
            [
                "java",
                "-XX:+UseParallelGC",
                "-cp",
                str(jar),
                "tlc2.TLC",
                "-workers",
                "auto",
                "-cleanup",
                "-config",
                "ApprovalFlow.cfg",
                "ApprovalFlow.tla",
            ],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
        )
        output = run.stdout + run.stderr
        if keep is not None:
            keep.mkdir(parents=True, exist_ok=True)
            (keep / "tlc.out").write_text(output)
            for name in ("ApprovalFlow.tla", "ApprovalFlow.cfg"):
                shutil.copy(work / name, keep / name)
        return output


PASSED = "Model checking completed. No error has been found."


def tla_jar() -> Path:
    if not TLA_CACHE.exists():
        TLA_CACHE.parent.mkdir(parents=True, exist_ok=True)
        with urllib.request.urlopen(TLA_URL) as response:  # noqa: S310 - pinned https URL
            data = response.read()
        if hashlib.sha256(data).hexdigest() != TLA_SHA256:
            raise Drift(f"tla2tools.jar from {TLA_URL} does not match the pinned SHA-256")
        TLA_CACHE.write_bytes(data)
    if hashlib.sha256(TLA_CACHE.read_bytes()).hexdigest() != TLA_SHA256:
        raise Drift(f"{TLA_CACHE} does not match the pinned SHA-256; delete it and rerun")
    return TLA_CACHE


def changed_since_sync() -> list[str]:
    result = subprocess.run(
        ["git", "diff", "--name-only", SYNC_COMMIT, "--", *COVERED_FILES],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        return [f"(could not diff against {SYNC_COMMIT}: {result.stderr.strip()})"]
    return [line for line in result.stdout.splitlines() if line]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--probe", choices=sorted(PROBES), help="check under a changed assumption")
    parser.add_argument("--keep", type=Path, help="copy the spec, config and TLC output here")
    args = parser.parse_args()

    if shutil.which("java") is None:
        print("java not found: install a JDK 11 or newer", file=sys.stderr)
        return 2
    try:
        guards = read_guards()
        jar = tla_jar()
    except Drift as drift:
        print(f"MODEL DRIFT: {drift}", file=sys.stderr)
        return 2

    print("Guards read from the code:")
    for name, present in guards.items():
        print(f"  {name:28} {'present' if present else 'MISSING'}")
    changed = changed_since_sync()
    if changed:
        print(f"\nCovered files changed since sync commit {SYNC_COMMIT}: {', '.join(changed)}")
        print("Re-read them against ApprovalFlow.tla before trusting a pass.")

    constants = {**guards, "AssumeFreshCallIds": True, **PROBES.get(args.probe or "", {})}

    # The model must reach the cases it claims to check, or a pass means nothing.
    for witness in WITNESSES:
        if f"Invariant {witness} is violated" not in run_tlc(jar, constants, (witness,), False):
            print(f"\nMODEL DRIFT: {witness} held, so the model never reaches that case.")
            return 2

    output = run_tlc(jar, constants, PROPERTIES, True, args.keep)
    print()
    print("\n".join(line for line in output.splitlines() if not line.startswith("Picked up")))
    if PASSED in output:
        return 0
    if "is violated" in output or "Deadlock reached" in output:
        return 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
