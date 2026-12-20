---
name: verify-approval-flow
description: Model-check Mote's operator approval flow with TLA+ and TLC. Use when a change touches decide_approval, _approved, _decide or _decide_plain in control.py, run_once or _pause in worker.py, build_tools or the paused-run resume in runtime.py, paused_run in store.py, the agent_approvals or agent_paused_runs tables, or job statuses.
---

# Verify the approval flow

`formal/approval-flow/ApprovalFlow.tla` models one job's approval pause as the code runs
it: the SDK stops before a tool with `approval = "always"`, the worker saves the run and
one `agent_approvals` row per paused call, the operator runs `personal-agent approve` or
`deny`, and a worker resumes the job. Two workers, lost database sessions, worker
crashes, run errors and `personal-agent retry` interleave with all of it.

## What it promises

1. **No tool runs before its own approval.** A paused call's tool body runs only when
   that call's `agent_approvals` row says `approved`. Harm if broken: Mote acts for the
   user without their yes.
2. **Each pending request ends in exactly one decision.** The operator decides a
   request at most once, nothing reopens a decided request, the job waits in
   `waiting_approval` while any request is pending, and every pending request is
   eventually decided when the operator answers. Harm if broken: a denial is overturned,
   or a request is stuck where `approve` and `deny` refuse it.

## Run it

```sh
uv run python formal/approval-flow/check.py
```

It needs Java 11 or newer. The first run downloads TLC `v1.7.4` (`tla2tools.jar`) into
`~/.cache/mote-formal/` and checks its pinned SHA-256. A run takes about 15 seconds.

It first prints each guard it read from the source (`present` or `MISSING`), then
checks two witnesses (a tool does run after approval; a denied call does resume) so a
pass cannot be vacuous, then runs TLC on the properties.

- Exit 0: every property holds in the model.
- Exit 1: TLC found a counterexample. The trace follows.
- Exit 2: the model no longer matches the code (a covered function is gone, or a
  witness held), or the tool could not run. Fix the model or the script, not the code.

Read every result with the pstack `/statechart` skill: on a violation it tells the
shortest path in plain words, and on a pass it draws how the job moves between states.
Run `check.py --keep DIR` to get the spec, the generated config and TLC's output in
`DIR` to hand to it.

## Is it a bug or a modelling error?

A guard printed `MISSING` reaches the model as `FALSE`. If your change removed or
weakened that check, a counterexample is the consequence of your change: treat it as a
real bug. If your change only moved or reworded the check, the snippet in
`read_guards()` no longer matches: update the snippet so the guard reads `present`
again, and confirm the check still does what the model says.

A counterexample with every guard `present` means either the code has a real race or
the model allows a step the code cannot take. Check each step of the trace against the
code table below. If a step is impossible in the code, fix the action in the spec and
say why in its comment. Never weaken a property to make a run pass.

## Code each part stands for

| Model | Code |
| --- | --- |
| `WorkerStartsJob` | `worker.run_once` (lock, pick `queued`/`running`, mark `running`) and `runtime` resume from `store.paused_run`, which raises `ValueError` on a saved call with no decision |
| `ModelCallsApprovalTool` | the model's tool call; `runtime.build_tools` sets `needs_approval=True` for `approval = "always"` |
| `SdkInvokesTool`, `ToolAllowed` | `control.invoke_tool` → `_decide` / `_decide_plain` → `_approved` and the `status != "running"` check, on a pooled connection |
| `WorkerSavesPause` | `worker._pause` upserts on `(job_id, call_id)` |
| `WorkerCompletes`, `RunRaises` | the end of `worker.run_once` |
| `WorkerDies`, `SessionLost`, `OrphanedRunEnds` | a crashed worker, and AGENTS.md's "a database disconnect can release ownership before execution stops" |
| `OperatorRetries` | `store.retry` |
| `OperatorDecides`, `OperatorReads`/`OperatorWrites` | `control.decide_approval`, atomic under the job row lock, split in two without it |

| Guard constant | Snippet `check.py` looks for |
| --- | --- |
| `GuardDecideChecksPending` | `request["decision"] != "pending"` in `decide_approval` |
| `GuardDecideChecksWaiting` | `status != "waiting_approval"` in `decide_approval` |
| `GuardDecideLocksJob` | `.where(jobs.c.id == job_id).with_for_update()` in `decide_approval` |
| `GuardExecChecksApproved` | `await _approved(` twice in `_decide`, once in `_decide_plain` |
| `GuardExecChecksRunning` | `status != "running"` in `_decide` and `_decide_plain` |
| `GuardSdkPausesCall` | `replace(tool, needs_approval=True)` for `approval.get(tool.name) == "always"` in `build_tools` |
| `GuardWorkerSkipsWaiting` | `jobs.c.status.in_(["queued", "running"])` in `run_once` |
| `GuardResumeHonorsDecisions` | `if approved: start.approve(call) else: start.reject(call` in `runtime.py` |
| `PauseReopensDecided` | the `agent_approvals` upsert in `_pause` sets `"decision"` on conflict |

## Bounds and assumptions

Checked exhaustively for one job, two workers, three call ids, two argument values and
up to three faults. It assumes the model never repeats a call id within one job
(`AssumeFreshCallIds`) and that the Agents SDK runs an approved interruption once and
never a rejected one.

Not covered: several jobs, the read-only built-in path (it checks approval but not job
status), effect deduplication, at-least-once repeats of an approved call, goal pauses,
revisions and grants, the `allow_args` validator, and SDK internals.

## Known findings

- `--probe reused-call-ids`: if the model repeats a call id after the operator denied
  it, `_pause`'s upsert sets the denied row back to `pending`, so the operator can be
  asked again and approve it. `DecidedStaysDecided` fails. Holds today only because
  model providers issue fresh call ids.
- `--probe database-check-alone`: `_approved` matches on job, tool and argument hash,
  not call id. If resume ever ran a denied call, an approved call with the same
  arguments in the same job would let it through. `NoToolRunsBeforeItsApproval` fails.
  The SDK pause and the resume's `start.reject` are what hold property 1 today; removing
  `_approved` alone still passes.

## Keep it in step

Coverage: `src/personal_agent/control.py` (`decide_approval`, `invoke_tool`, `_decide`,
`_decide_plain`, `_approved`), `src/personal_agent/worker.py` (`run_once`, `_pause`),
`src/personal_agent/runtime.py` (`build_tools`, paused-run resume), `src/personal_agent/store.py`
(`paused_run`, `retry`).

Sync commit: `879c6f5`, also `SYNC_COMMIT` in `check.py`. `check.py` lists covered
files that changed since then. Move the sync commit forward, in both places, only after
you have read the changed code against the tables above and the spec still describes it.

When a change is intended (a new status, a new decision, a new guard): add the variable,
action or constant to `ApprovalFlow.tla` with a comment naming the code, add its snippet
to `read_guards()`, rerun, and confirm the witnesses still fire. Then break the new
guard in a scratch edit and confirm `check.py` exits 1 before you revert it.
