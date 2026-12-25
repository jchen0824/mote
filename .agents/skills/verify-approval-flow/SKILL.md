---
name: verify-approval-flow
description: Model-check Mote's operator approval flow with TLA+ and TLC. Use when a change touches decide_approval, _approved, _decide or _decide_plain in control.py, run_once or _pause in worker.py, build_tools, the tools' approval ids or the paused-run resume in runtime.py, paused_run in store.py, models.Paused, the agent_approvals or agent_paused_runs tables, or job statuses.
---

# Verify the approval flow

`formal/approval-flow/ApprovalFlow.tla` models one job's approval pause as the code runs
it: the SDK stops before a tool with `approval = "always"`, the worker saves the run
under a new `pause_id` and one new `agent_approvals` row per paused call, each keyed by
a UUID Mote makes, the operator runs `personal-agent approve` or `deny` on that UUID,
and a worker resumes the job and hands each approved call's tool its approval id. A
request's identity in the model is its row id; the provider's call id is a column that
the provider may repeat. Two workers, lost database sessions, worker
crashes, run errors and `personal-agent retry` interleave with all of it.

## What it promises

1. **No tool runs before its own approval.** A paused call's tool body runs only when
   that call's own `agent_approvals` row says `approved`, not another row for the same
   tool and arguments, and not a row from an earlier pause with the same call id. Harm if broken: Mote acts for the
   user without their yes.
2. **Each pending request ends in exactly one decision.** The operator decides a
   request at most once, nothing reopens a decided request, the job waits in
   `waiting_approval` while any request is pending, and every pending request is
   eventually decided when the operator answers. Harm if broken: a denial is overturned,
   or a request is stuck where `approve` and `deny` refuse it.

## Run it

```sh
uv run python formal/approval-flow/check.py         # the code as it is
make check-formal                                   # what CI's formal job runs (--ci)
```

It needs Java 11 or newer. The first run downloads TLC `v1.7.4` (`tla2tools.jar`) into
`~/.cache/mote-formal/` and checks its pinned SHA-256. A run takes about 15 seconds;
`--ci` takes about a minute.

`--ci` runs the real check, then the probes in `MUST_PASS` (a repeated call id, and
resume running every saved call), which must still pass on the current code, then each
probe set in `EXPECTED_VIOLATIONS`, which must find a counterexample: that shows the
model still catches the weak spots MOT-33 fixed. `--probe` can be repeated to combine
probes.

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
| `WorkerStartsJob`, `Candidates` | `worker.run_once` (lock, pick `queued`/`running`, mark `running`) and `runtime` resume from `store.paused_run`, which raises `ValueError` on a saved call with no decision, approves a call and records its approval id in `approved`, or rejects it |
| `ModelCallsApprovalTool` | the model's tool call; `runtime.build_tools` sets `needs_approval=True` for `approval = "always"`; `models.Paused` refuses a call id twice in one pause (a failed run, `RunRaises`) |
| `SdkInvokesTool`, `ToolAllowed` | the tool takes `approved[context.tool_call_id]` once (`take_approval`) and calls `control.invoke_tool(..., approval_id=...)` → `_decide` / `_decide_plain` → `_approved` and the `status != "running"` check, on a pooled connection |
| `WorkerSavesPause` | `worker._pause`: a new `pause_id` on the saved run and new rows with new UUIDs (`PauseKeysByCallId` FALSE); the old code upserted on `(job_id, call_id)` |
| `WorkerCompletes`, `RunRaises` | `store.record_answer`, and the end of `worker.run_once`, which repeats that write or keeps an answered job `completed` when saving its workspace fails |
| `WorkerDies`, `SessionLost`, `OrphanedRunEnds` | a crashed worker, and AGENTS.md's "a database disconnect can release ownership before execution stops" |
| `OperatorRetries` | `store.retry` |
| `OperatorDecides`, `OperatorReads`/`OperatorWrites` | `control.decide_approval` on an approval UUID, atomic under the job row lock, split in two without it |

| Guard constant | Snippet `check.py` looks for |
| --- | --- |
| `GuardDecideChecksPending` | `request["decision"] != "pending"` in `decide_approval` |
| `GuardDecideChecksWaiting` | `status != "waiting_approval"` in `decide_approval` |
| `GuardDecideLocksJob` | `.where(jobs.c.id == job_id).with_for_update()` in `decide_approval` |
| `GuardExecChecksApproved` | `await _approved(connection, job_id, spec, arguments, approval_id)` twice in `_decide`, once in `_decide_plain` |
| `GuardExecChecksOwnApproval` | `approvals.c.id == approval_id` and `if approval_id is None: return False` in `_approved` |
| `GuardExecChecksRunning` | `status != "running"` in `_decide` and `_decide_plain` |
| `GuardSdkPausesCall` | `replace(tool, needs_approval=True)` for `approval.get(tool.name) == "always"` in `build_tools` |
| `GuardWorkerSkipsWaiting` | `jobs.c.status.in_(["queued", "running"])` in `run_once` |
| `GuardResumeHonorsDecisions` | `if decided.approved: approved[call.call_id or ""] = decided.approval_id` then `start.approve(call) else: start.reject(call` in `runtime.py` |
| `GuardResumeReadsThisPause` | `approvals.c.pause_id == saved["pause_id"]` in `store.paused_run` |
| `PauseKeysByCallId` | a `_pause` upsert whose `index_elements` name `call_id` (printed `yes`/`no`; `no` today) |
| `PauseReopensDecided` | a `_pause` upsert that sets `"decision"` on conflict (printed `yes`/`no`; `no` today) |

## Bounds and assumptions

The real check is exhaustive for one job, two workers, three call ids, two argument
values, up to four approval rows and up to three faults (`BOUNDS` in `check.py`), and
assumes the model never repeats a call id within one job (`AssumeFreshCallIds`). A run
that drops that assumption, such as `reused-call-ids`, uses `SMALL_BOUNDS` (two call
ids, three approval rows, two faults), because repeats multiply the states past what a
CI run can hold.

It assumes the Agents SDK runs an approved interruption once and never a rejected one,
and that `context.tool_call_id` is the interruption's call id. The SDK also treats an
approved call id as approved for the rest of that run, so a repeated id would not
pause; `runtime.take_approval` hands each approval id out once, so such a repeat
reaches `_approved` with no id and is refused. The model does not include that path
(`ModelCallsApprovalTool` always pauses); `test_a_resumed_tool_uses_its_approval_once`
covers it.

Not covered: several jobs, the read-only built-in path (it checks approval but not job
status), effect deduplication, at-least-once repeats of an approved call, goal pauses,
revisions and grants, the `allow_args` validator, and SDK internals.

## Findings fixed by MOT-33

These held on main at `879c6f5` only because providers issue fresh call ids and the
SDK honours a rejection. The `old-design` probe sets the shape of that code back, and
`--ci` requires each of these to fail:

- `--probe old-design --probe reused-call-ids`: `_pause` upserted on
  `(job_id, call_id)` and reset the row to `pending`, so a repeated call id reopened a
  denied request. `DecidedStaysDecided` fails. Now each pause writes new rows.
- `--probe old-design --probe database-check-alone`: `_approved` matched any approved
  row with the same job, tool and argument hash, so if resume ever ran a denied call,
  an approved identical call let it through. `NoToolRunsBeforeItsApproval` fails. Now
  `_approved` checks the call's own approval id.
- `--probe resume-reads-all-pauses --probe reused-call-ids`: why `paused_run` filters
  on the saved `pause_id`. Without it, a repeated call id can resume on an earlier
  pause's approval. `NoToolRunsBeforeItsApproval` fails.

On the current code, `--probe reused-call-ids` and `--probe database-check-alone` each
pass, and `--ci` requires that.

## Keep it in step

Coverage: `src/personal_agent/control.py` (`decide_approval`, `invoke_tool`, `_decide`,
`_decide_plain`, `_approved`), `src/personal_agent/worker.py` (`run_once`, `_pause`),
`src/personal_agent/runtime.py` (`build_tools`, the tools' approval ids, paused-run
resume), `src/personal_agent/store.py` (`paused_run`, `retry`),
`src/personal_agent/models.py` (`Paused`).

Sync commit: `879c6f5`, also `SYNC_COMMIT` in `check.py`. `check.py` lists covered
files that changed since then. Move the sync commit forward, in both places, only after
you have read the changed code against the tables above and the spec still describes it.

When a change is intended (a new status, a new decision, a new guard): add the variable,
action or constant to `ApprovalFlow.tla` with a comment naming the code, add its snippet
to `read_guards()`, rerun, and confirm the witnesses still fire. Then break the new
guard in a scratch edit and confirm `check.py` exits 1 before you revert it.
