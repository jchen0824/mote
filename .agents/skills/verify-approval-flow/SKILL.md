---
name: verify-approval-flow
description: Model-check Mote's operator approval flow with TLA+ and TLC, and check logged integration runs against the model. Use when a change touches decide_approval, _approved, _decide or _decide_plain in control.py, run_once or _pause in worker.py, build_tools, the tools' approval ids or the paused-run resume in runtime.py, paused_run in store.py, models.Paused, the agent_approvals or agent_paused_runs tables, or job statuses.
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
`--ci` takes one to two minutes.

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

## Check real runs against the model

`check.py` reads the code's checks and explores the design. `check_traces.py` ties runs
of the code to that design:

```sh
make check-integration                                                      # what CI runs
uv run python formal/approval-flow/check_traces.py test-results/step-logs   # the last run again
uv run python formal/approval-flow/check_traces.py                          # the examples alone
```

The app has no code for this. The `database` fixture adds the PostgreSQL triggers in
`tests/job_trace.py` to the database it creates for each test. As a transaction commits,
they record the state it leaves each job in (status, attempts, saved pause and approval
rows) and each tool call it audited. A transaction that never commits leaves nothing, and
a worker in a separate process is recorded like any other. The fixture saves the records
to one file per test in `test-results/step-logs/`.

`check_traces.py` names each change by comparing the job before and after it. Each job
becomes one trace, and TLC looks for a run of `ApprovalFlow` that takes the same steps and
is in the recorded state after each (`TraceApprovalFlow.tla`). A change with no name is
`unknown`, which the model never allows. The guards are fixed at the intended design
there, so a check missing from the code fails the trace instead of relaxing the model.

| Step | Recorded change | Model action |
| --- | --- | --- |
| `start` | one more attempt | `WorkerStartsJob` |
| `pause` | `running` to `waiting_approval` | `WorkerSavesPause` |
| `decide` | an approval row's decision | `OperatorDecides` |
| `call` | a new `agent_action_attempts` row | `SdkInvokesTool` if the call got through, else no change |
| `complete` | to `completed`, in the session of the worker that started the job | `WorkerCompletes` |
| `answer` | to `completed`, in another session (`store.record_answer`) | `WorkerCompletes`; that attempt's own `complete` or `fail` must then leave the job as it is |
| `fail` | to `failed` in the worker's session, or an error on a completed job | `RunRaises` |
| `stop` | to `failed` in another session (`stop` in `evaluation/tools_cli.py`) | `EvaluationStopsJob` |
| `retry` | `failed` to `queued` | `OperatorRetries` |

No table holds the approval id a call was handed. `note_approvals` in `tests/job_trace.py`
wraps `control._decide` during tests and passes that id to the trigger in a setting that
lasts for the call's transaction.

- Exit 0: the model allows every step.
- Exit 1: a run took a step the model forbids. The steps up to it are printed. Decide
  whether the code or the model is wrong as below.
- Exit 2: the check cannot be trusted. Every run first judges two allowed examples and one
  forbidden example per rule (`FORBIDDEN`), each of which must stop at its known step.
  It also requires every kind of step in `MUST_LOG` to appear, so running a
  few tests by hand ends here too.

What a trace does not show:

- Only orderings the integration tests produce are checked, one job at a time. They
  include the random orders in `tests/test_job_states.py`, which differ from run to run.
- A tool call records the approval id it was handed, not the provider's call id, so a
  resume that hands one approved call another approved call's id passes when the tool and
  arguments are the same.
- A tool call made in a separate process, as one crash test does, or refused as malformed
  is recorded without its approval id, as if the tool needed none.
- A crash or a lost session leaves no line. A second `start` is read as one of them; the
  lock itself is not recorded. A replaced worker that still saves its result is caught.
  One that saves its answer early is not, because `store.record_answer` uses a pooled
  session. `test_an_attempt_that_lost_the_job_cannot_save_its_answer` covers that.
- For the same reason, a run that lost its session can still save its answer while no
  other worker has started the job. The model has no such step, and because the lost
  session leaves no line, the trace reads as if the worker had kept it.
- A decision or retry that raises changes nothing and is not recorded.
- For a tool that needs no approval, only the job's status is checked. Grants, goal
  state, deduplication, argument allow lists and what a tool did are not in the model.
- `enqueue` and `ingest` are not steps, so a trace starts at the first `start` or call.
- Tests marked `untraced` replace the schema, and the triggers with it.
  `test_tool_call_rules.py` carries the mark too: it writes jobs straight into a state, so they
  have no steps to check.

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
| `EvaluationStopsJob` | `stop` in `evaluation/tools_cli.py`, after its timeout cancelled the worker |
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
and that `context.tool_call_id` is the interruption's call id. When the model repeats a
call id within one run, resumed or not, Agents SDK 0.30.0 never reaches the tool again: it
skips a repeat with the same arguments and keeps going, and it raises
`ModelBehaviorError` for one with other arguments, which fails the job. A new run of the
job, such as a retry, does pause again under an old id, and that call gets its own
approval row.
`test_the_sdk_runs_a_repeated_call_id_once_and_asks_again_only_in_a_new_run` checks this
against the installed SDK, so an upgrade that changes it fails a test. `runtime.take_approval` is the backstop: it
hands each approval id out once, so a repeat that did reach the tool would reach
`_approved` with no id and be refused (`test_a_resumed_tool_uses_its_approval_once`). The
model does not include that path (`ModelCallsApprovalTool` always pauses).

Three gaps are left out of the model on purpose, because the random-order test in
`tests/test_job_states.py` checks them on the real code after every step
([its rules](../../../docs/state-tests.md)). That test samples orders, so it is evidence
and not an exhaustive check:

| Not in the model | Rule in `test_job_states.py` |
| --- | --- |
| grants | `nothing_runs_without_a_grant` |
| recording an effect at most once | `an_external_call_is_recorded_at_most_once` |
| `ingest()` while a job is paused | `a_waiting_job_is_left_alone` |

Also not covered: several jobs, the read-only built-in path (it checks approval but not
job status), at-least-once repeats of an approved call, goal pauses, the `allow_args`
validator, and SDK internals.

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
resume), `src/personal_agent/store.py` (`paused_run`, `record_answer`, `retry`),
`src/personal_agent/models.py` (`Paused`),
`src/personal_agent/evaluation/tools_cli.py` (`stop`).

Sync commit: `3b8e7d7`, also `SYNC_COMMIT` in `check.py`. `check.py` lists covered
files that changed since then. Move the sync commit forward, in both places, only after
you have read the changed code against the tables above and the spec still describes it.

A new kind of change to a job's status, saved run or approvals needs no extra code to be
recorded. The trace check fails on it until `name_steps` in `check_traces.py` can name it
and the model allows it. If the change is in a new table, add a trigger for that table to
`tests/job_trace.py`.

When a change is intended (a new status, a new decision, a new guard): add the variable,
action or constant to `ApprovalFlow.tla` with a comment naming the code, add its snippet
to `read_guards()`, rerun, and confirm the witnesses still fire. Then break the new
guard in a scratch edit and confirm `check.py` exits 1 before you revert it.
