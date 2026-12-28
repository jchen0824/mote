# Random orders of job steps

`tests/test_job_states.py` runs events, approvals, denials and crashes against real
PostgreSQL and the real worker in orders nobody wrote down. Hypothesis picks each step.
After every step the test reads the tables and checks the rules below. When a rule
breaks, the test drops steps for as long as the same check still fails, and prints what
is left as a `replay(world, [...])` call. Paste that call into a test to run the order
again. Hypothesis can shrink a failure itself, but it stops after five minutes, which
left most of the steps in; dropping whole steps takes seconds.

It runs in `make check-integration`, 60 runs of up to 30 steps each time. CI tries new
orders on every run, so it can fail on a pull request that did not cause the problem;
treat that as a bug found. To search longer:

```sh
TEST_DATABASE_URL=... MOTE_STATE_EXAMPLES=500 uv run pytest tests/test_job_states.py
```

`make check-integration` then replays every job of these runs on the approval flow's TLA+
model, like the jobs of any other test
([check_traces.py](../formal/approval-flow/check_traces.py)).

## Rules checked after every step

| Rule | What it means |
| --- | --- |
| `an_external_call_is_recorded_at_most_once` | A call has one effect at most. Once it is recorded, the tool's server is not called for it again. |
| `nothing_runs_without_a_grant` | Every call and effect has a grant for its goal, or an install-wide one. |
| `nothing_runs_without_its_own_approval` | A resumed run makes an `approval = "always"` call only as often as the operator approved those arguments in the pause it resumed from. |
| `a_denial_is_recorded_once` | Each denial has one `denied_by_operator` record. The rule above shows that it ran nothing. |
| `a_decision_is_final` | A request never changes except from pending to decided. |
| `a_waiting_job_is_left_alone` | A job waits exactly while it has a pending request. No worker picks it up, and no event changes a paused job's prompt or revision. |
| `only_a_runnable_job_acts` | Only a queued or running job calls a tool, and only on its goal's current revision. A completed job never changes. |

At the end of each run the test answers what is pending and lets every job finish, so a
job that can no longer move also fails it. A worker that lost its session stays until
then and tries one more call, which must do nothing. A run that ends in an unexpected
error fails the test too.

## Steps it mixes

- A new, stale or repeated calendar event, a plain task, and a late grant.
- The operator approves, denies, tries to change a decision, or retries a failed job.
- A worker starts, or a second one starts and must be turned away.
- The model asks for one or two tools, repeats its last call under the same call id,
  finishes, or fails. A run that uses up its 20 model turns fails too.
- The tool's server answers or reports an error.
- The worker dies while it waits for the model or the server, or just before any one of
  its database statements or commits.
- The worker loses the database session that holds the workspace lock and keeps running
  while another worker takes over.

## What is real

`tests/worker_harness.py` runs `worker.run_once` with `runtime.SandboxRunner`, its resume
code, the early save of an answer (`store.record_answer`), the tools from `build_tools`,
`control.invoke_tool`, and the Agents SDK runner and session. The model, the MCP server and the Docker sandbox are stand-ins. A dead worker is
simulated in the test process: its database sessions are terminated and none of its code
reaches the database again. `test_foundation.py` kills a real process.

## What it does not cover

- It samples orders, so a pass is evidence and not proof. `make check-formal` checks every
  order, but of a small model of one job.
- An external call is still delivered at least once. A worker that dies between the call
  and the commit leaves it unrecorded, and the test accepts that the next run repeats it.
- A bug that needs a rare order can pass one CI run and fail a later one.
- The check of an approval's own id in `control._approved` backs up the SDK, which already
  refuses to run a denied call. Breaking one of the two changes nothing this test can see.
  `test_approvals.py` and the model cover that check alone.
- Nothing else happens while a tool call is open. The goal or job row is locked for that
  time, so an event would wait.
- Pausing a goal, `notify` and quiet hours, `save_brief`, host CLI tools, timeouts,
  argument checks, the sandbox and its memory have their own tests.
