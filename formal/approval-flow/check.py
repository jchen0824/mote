"""Check Mote's approval flow with TLC.

Reads the guards that ApprovalFlow.tla models out of the current source, writes a TLC
config with them, and runs TLC. A guard that is missing from the code reaches the model
as FALSE, so removing a check in the code shows up here as a counterexample.

    uv run python formal/approval-flow/check.py            # the real check
    uv run python formal/approval-flow/check.py --probe reused-call-ids
    uv run python formal/approval-flow/check.py --probe old-design --probe reused-call-ids \
        --expect-violation
    uv run python formal/approval-flow/check.py --ci       # what CI runs

Exit 0: every property holds. Exit 1: TLC found a violation (trace printed).
Exit 2: the model no longer matches the code (a covered function is gone or moved),
or the tool could not run. Exit 2 is a modelling problem, not a finding.
With --expect-violation, exits 0 and 1 swap: the run must find a counterexample.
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
SYNC_COMMIT = "3b8e7d7"
COVERED_FILES = (
    "src/personal_agent/control.py",
    "src/personal_agent/worker.py",
    "src/personal_agent/runtime.py",
    "src/personal_agent/store.py",
    "src/personal_agent/models.py",
    "src/personal_agent/evaluation/tools_cli.py",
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


def _pause_keys_by_call_id(source: str) -> bool:
    """worker._pause: does an upsert conflict on the approvals' call_id?"""
    for node in ast.walk(ast.parse(source)):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr.startswith("on_conflict")
        ):
            for keyword in node.keywords:
                if keyword.arg == "index_elements" and "call_id" in ast.unparse(keyword.value):
                    return True
    return False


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
    approved = _squash(_function(control, "_approved"))
    paused_run = _squash(_function(PACKAGE / "store.py", "paused_run"))
    build_tools = _squash(_function(PACKAGE / "runtime.py", "build_tools"))
    run_once = _squash(_function(PACKAGE / "worker.py", "run_once"))
    pause = _function(PACKAGE / "worker.py", "_pause")
    return {
        "GuardDecideChecksPending": 'request["decision"]!="pending"' in decide_approval,
        "GuardDecideChecksWaiting": 'status!="waiting_approval"' in decide_approval,
        "GuardDecideLocksJob": ".where(jobs.c.id==job_id).with_for_update()" in decide_approval,
        # Both _decide paths that run a tool, and the plain-task path, each passing
        # the approval id the tool was handed.
        "GuardExecChecksApproved": decide.count(
            "await_approved(connection,job_id,spec,arguments,approval_id)"
        )
        >= 2
        and "await_approved(connection,job_id,spec,arguments,approval_id)" in decide_plain,
        "GuardExecChecksOwnApproval": "approvals.c.id==approval_id" in approved
        and "ifapproval_idisNone:returnFalse" in approved,
        "GuardExecChecksRunning": 'status!="running"' in decide
        and 'status!="running"' in decide_plain,
        "GuardSdkPausesCall": "replace(tool,needs_approval=True)" in build_tools
        and 'approval.get(tool.name)=="always"' in build_tools,
        "GuardWorkerSkipsWaiting": 'jobs.c.status.in_(["queued","running"])' in run_once,
        "GuardResumeHonorsDecisions": 'ifdecided.approved:approved[call.call_idor""]'
        "=decided.approval_idstart.approve(call)else:start.reject(call"
        in _squash((PACKAGE / "runtime.py").read_text()),
        "GuardResumeReadsThisPause": 'approvals.c.pause_id==saved["pause_id"]' in paused_run,
        "PauseKeysByCallId": _pause_keys_by_call_id(pause),
        "PauseReopensDecided": _pause_reopens_decided(pause),
    }


PROBES = {
    # Drop the assumption that the model never repeats a call id within a job.
    "reused-call-ids": {"AssumeFreshCallIds": False},
    # Resume runs every saved call, so only the database check in control._approved
    # stands between a denied call and its tool.
    "database-check-alone": {"GuardResumeHonorsDecisions": False},
    # The design before MOT-33 (main at 879c6f5): one row per (job_id, call_id), reset
    # to pending on conflict, read for every pause, and _approved matching any approved
    # row with the same tool and arguments.
    "old-design": {
        "PauseKeysByCallId": True,
        "PauseReopensDecided": True,
        "GuardResumeReadsThisPause": False,
        "GuardExecChecksOwnApproval": False,
    },
    # paused_run reads the decisions of every pause of the job, not just the saved one.
    "resume-reads-all-pauses": {"GuardResumeReadsThisPause": False},
}

# What `--ci` runs: the real check, then these probes, which must pass on the current
# code (a repeated call id never reopens a denial or runs on another approval), then
# the expected violations, which must fail, so the model is shown to catch the weak
# spots MOT-33 fixed and the guard that fixes them.
MUST_PASS = (("reused-call-ids",), ("database-check-alone",))
EXPECTED_VIOLATIONS = (
    ("old-design", "reused-call-ids"),
    ("old-design", "database-check-alone"),
    ("resume-reads-all-pauses", "reused-call-ids"),
)


# The bounds of the real check. A repeated call id multiplies the states, so runs that
# allow one use SMALL_BOUNDS: one worker and two call ids, still enough to deny a call,
# pause again on its id and resume.
BOUNDS = {
    "Workers": "{w1, w2}",
    "Calls": "{1, 2, 3}",
    "Args": "{a1, a2}",
    "MaxRequests": "4",
    "MaxFaults": "3",
}
SMALL_BOUNDS = {"Workers": "{w1, w2}", "Calls": "{1, 2}", "MaxRequests": "3", "MaxFaults": "2"}

PROPERTIES = (
    "NoToolRunsBeforeItsApproval",
    "AtMostOneDecision",
    "DecidedStaysDecided",
    "PendingCanBeDecided",
)
WITNESSES = ("Witness_NoToolEverRuns", "Witness_NoDenialEverResumes")


def write_config(
    path: Path,
    constants: dict[str, bool],
    invariants: tuple[str, ...],
    temporal: bool,
    bounds: dict[str, str] | None = None,
) -> None:
    lines = [
        "SPECIFICATION Spec",
        "CONSTANTS",
        *(f"    {name} = {value}" for name, value in {**BOUNDS, **(bounds or {})}.items()),
        "    NoWorker = NoWorker",
        *(f"    {name} = {'TRUE' if value else 'FALSE'}" for name, value in constants.items()),
        "INVARIANTS",
        "    TypeOK",
        *(f"    {name}" for name in invariants),
        *(["PROPERTIES", "    EveryPendingGetsDecided"] if temporal else []),
        "CHECK_DEADLOCK TRUE",
    ]
    path.write_text("\n".join(lines) + "\n")


def tlc(jar: Path, work: Path, module: str) -> str:
    """Run TLC on `module`.tla with `module`.cfg in `work` and return what it printed."""
    run = subprocess.run(
        [
            "java",
            "-XX:+UseParallelGC",
            # TLC unpacks its standard modules here; runs side by side must not share it.
            f"-Djava.io.tmpdir={work}",
            "-cp",
            str(jar),
            "tlc2.TLC",
            "-workers",
            "auto",
            "-cleanup",
            "-config",
            f"{module}.cfg",
            f"{module}.tla",
        ],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    return run.stdout + run.stderr


def run_tlc(
    jar: Path,
    constants: dict[str, bool],
    invariants: tuple[str, ...],
    temporal: bool,
    keep: Path | None = None,
    bounds: dict[str, str] | None = None,
) -> str:
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        shutil.copy(HERE / "ApprovalFlow.tla", work)
        write_config(work / "ApprovalFlow.cfg", constants, invariants, temporal, bounds)
        output = tlc(jar, work, "ApprovalFlow")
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


def check(
    jar: Path,
    guards: dict[str, bool],
    probes: list[str],
    keep: Path | None,
    bounds: dict[str, str] | None = None,
) -> int:
    constants = {**guards, "AssumeFreshCallIds": True}
    for probe in probes:
        constants.update(PROBES[probe])
    if bounds is None and not constants["AssumeFreshCallIds"]:
        bounds = SMALL_BOUNDS

    # The model must reach the cases it claims to check, or a pass means nothing.
    for witness in WITNESSES:
        witnessed = run_tlc(jar, constants, (witness,), False, None, bounds)
        if f"Invariant {witness} is violated" not in witnessed:
            print(f"\nMODEL DRIFT: {witness} held, so the model never reaches that case.")
            return 2

    output = run_tlc(jar, constants, PROPERTIES, True, keep, bounds)
    print("\n".join(line for line in output.splitlines() if not line.startswith("Picked up")))
    if PASSED in output:
        return 0
    if "is violated" in output or "Deadlock reached" in output:
        return 1
    return 2


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--probe",
        action="append",
        default=[],
        choices=sorted(PROBES),
        help="check under a changed assumption or design; repeat to combine",
    )
    parser.add_argument(
        "--expect-violation", action="store_true", help="succeed only if TLC finds one"
    )
    parser.add_argument(
        "--ci", action="store_true", help="the real check, then every expected violation"
    )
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
        # Pause* describe the shape of _pause rather than a check, so neither is a fault.
        shown = ("yes" if present else "no") if name.startswith("Pause") else None
        print(f"  {name:28} {shown or ('present' if present else 'MISSING')}")
    changed = changed_since_sync()
    if changed:
        print(f"\nCovered files changed since sync commit {SYNC_COMMIT}: {', '.join(changed)}")
        print("Re-read them against ApprovalFlow.tla before trusting a pass.")

    if not args.ci:
        print()
        result = check(jar, guards, args.probe, args.keep)
        if args.expect_violation and result in (0, 1):
            return 1 - result
        return result

    print("\n== The code as it is: every property must hold")
    if (result := check(jar, guards, [], args.keep)) != 0:
        return result
    for probes in MUST_PASS:
        print(f"\n== Probes {' + '.join(probes)}: every property must still hold")
        if (result := check(jar, guards, list(probes), None)) != 0:
            return result
    for probes in EXPECTED_VIOLATIONS:
        print(f"\n== Probes {' + '.join(probes)}: TLC must find a violation")
        result = check(jar, guards, list(probes), None)
        if result == 0:
            print(f"\nEXPECTED A VIOLATION under {' + '.join(probes)}; the model missed it.")
            return 1
        if result == 2:
            return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
