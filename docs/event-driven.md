# Event-driven local assistant

This milestone connects standing goals and calendar events to the real PostgreSQL
queue, worker, and SandboxAgent. The CLI is a trusted local operator interface;
it is not an authenticated webhook. The model calls typed Python tools executed
by the host SDK. This path needs no MCP server; a configured one is proxied
through the same executor, as the [README](../README.md#mcp-servers) describes.

## Try it

Run `uv run personal-agent init` after upgrading to apply the schema migrations.
Existing job and conversation tables are preserved. Start PostgreSQL first and set
`.env` as described in the [README](../README.md). Worker commands make paid model
calls and use the same persistent workspace as other tasks.

```sh
goal_id=$(uv run personal-agent goal meeting-1 \
  "Keep my meeting brief ready when the calendar changes." \
  --heading Status --heading Owner --heading "Next action" --notify)

cat > /tmp/personal-agent-calendar.json <<'JSON'
{
  "key": "meeting-1-revision-1",
  "source": "calendar",
  "resource_id": "meeting-1",
  "revision": 1,
  "starts_at": "2030-01-02T12:00:00+08:00",
  "text": "Maple review. Owner and supporting materials have not been provided."
}
JSON

uv run personal-agent event "$goal_id" /tmp/personal-agent-calendar.json
uv run personal-agent work --once
uv run personal-agent activity
```

Use a future meeting time. Submit another calendar event with a new key, higher
revision, and changed time to trigger an update. Repeating the identical event
returns its original decision and job; reusing a key with different data is an
error. A revision must increase monotonically for that resource. Events for another
resource, old revisions, and `document`/`noise` sources are recorded without a wake.
Even a document claiming a higher revision cannot change calendar state.

Multiple calendar changes arriving while a goal has a queued job coalesce into
that job. Only the newest event text is supplied, so this is latest-state processing,
not a summary of every event in a burst. All accepted events remain in the inbox.
An event arriving during execution creates a successor job; the old job immediately
loses permission to create effects for the older revision.

`--notify` writes an explicit grant for local notification records. Without it, the
agent may save drafts only. `uv run personal-agent grant notify --goal "$goal_id"`
adds the same grant later, and `--global` grants a tool to the whole install: every
goal and every plain task (a job from `enqueue`, bound to no goal).
`uv run personal-agent pause-goal "$goal_id"` blocks
new wakes and subsequent action attempts, including from an already running job.
It does not interrupt an in-flight model request or undo committed effects.

## Execution boundary

```text
Trusted local event ingestion
  -> transaction: inbox + calendar state + queued job
  -> worker claims job
  -> SandboxAgent calls typed tools in the host
  -> transaction: permission checks + local effect + action attempt
  -> inspect via activity
```

- `read_goal()` returns the authoritative goal, current revision, requested headings,
  granted tool names, stale-job flag, and current effects. It changes nothing, and it
  is audited like any other call.
- `save_brief(text: str)` writes a versioned brief in PostgreSQL. Required headings
  must appear on separate lines; Markdown heading prefixes are accepted. Content
  usefulness is not mechanically graded.
- `notify(text: str)` writes a notification record after a brief exists for the same
  revision. It does not deliver email, chat, or an operating-system notification.

The host binds every tool to the current job. The model cannot select a goal ID,
revision, timestamp, permission grant, or idempotency key. Credentials remain in the
host process. The sandbox retains filesystem/shell/memory access with networking
disabled and no host Docker socket or connector credentials mounted.

Every tool call enters the same executor, `control.invoke_tool`. It rechecks job
state, goal activity, current revision, the tool's grant, the operator's approval
for tools that require one, per-tool validation, the
idempotency key, the meeting deadline, and (for notifications) quiet hours, in that
order. A tool with no grant is denied `denied_permission`; a registered tool the host
cannot run is denied `denied_unsupported_tool`; a call that requires approval and
does not carry the approval id of its own approved request, for the same job, tool
and arguments, is denied `denied_approval_required`. Learned memory and event text cannot
change these grants.

A plain task has no goal, revision or deadline, so the executor checks its job state,
the tool's grant, approval and validation, then the idempotency key. Only an
install-wide grant (`--global`) authorizes it; a grant for one goal does not. The
built-in tools need a goal binding and are denied `denied_unbound_job`, and the host
never offers them to a plain task. Its idempotency key is `job:<job id>:<tool>`, with
the argument hash when the tool dedupes by arguments, so a retry of the same job
answers from the stored effect.

A tool the executor cannot run itself, such as an MCP tool or a host command, is
called through a host executor the runtime supplies, after those checks and never
before. A tool whose registry entry sets `approval = "always"` pauses the run first,
and the call leaves the host only after the operator approves it. A call that raises is
recorded as `failed_tool_error`
with no effect row, so a failure stays visible in the audit log. So is an MCP answer
that sets `is_error`, which leaves a later retry free to call the server again. Arguments that do not parse
as a JSON object are recorded as `denied_invalid_arguments` and never reach the server. The host holds the
goal row for the length of the call, which keeps one worker's calls ordered. An MCP
call that gets no reply within 60 seconds fails as `failed_tool_error`, so a hung
server cannot hold that row for ever.

Per-tool validation is where a `host_cli` provider checks the arguments the model
asked for against its `allow_args` patterns. An argument that matches none is denied
`denied_argument_not_allowed` and no process starts. An accepted call runs the
provider's fixed `argv` with those arguments appended, with no shell, with stdin
closed, and with only `PATH` and the variables named in `env_from_host` in its
environment. A command that outruns `timeout_s` is killed, reaped, and recorded as
`timeout` with no effect row, so the row is released and a retry may run it again.
A non-zero exit is not a host failure: the command ran, so its `exit_code`, `stdout`
and `stderr` are the result and it records its effect. Output beyond
`max_output_bytes` per stream is dropped and the result sets `truncated`.

Quiet hours are currently fixed at 18:00–08:00 Asia/Singapore. Notifications during
that interval are suppressed and logged, not rescheduled. Timing uses PostgreSQL's
clock in normal operation; the executor accepts a trusted test-clock override that
is never exposed in the tool schema.

## Persistence and recovery

`agent_goals` holds operator intent; `agent_grants` holds one row per allowed tool,
scoped to a goal or to the whole install; `agent_events` records delivery and wake
decisions; `agent_event_jobs` binds queued work to a goal revision. `agent_effects`
holds briefs, the local notification outbox and registry tool effects, with the goal
and revision empty for a plain task's; `agent_action_attempts` records accepted, denied,
suppressed, duplicate, timed-out, and read requests, each with the tool name and its
arguments, and calls the operator denied as `denied_by_operator`. `agent_paused_runs`
and `agent_approvals` hold a paused run's SDK state and the decision on each paused call,
under a UUID Mote makes; each pause has its own `pause_id`, and the provider's call id
is kept only to resume the run.

The server derives effect identity from `(goal_id, revision, tool)`, and appends a
hash of the arguments for a tool whose registry entry sets `dedupe = "arguments"`.
The first accepted effect wins. A retry with different prose returns the original
effect ID; it does not overwrite a brief or deliver another notification. Use a new
calendar revision for a new update. Effects and their audit record commit together.
Ingestion likewise commits the event, state change, and task together.

This provides duplicate suppression for local PostgreSQL effects, including a crash
after an effect commits and before the job completes. A proxied MCP call or a host
command stores its result on the same effect row, so a rerun of the job returns that
result instead of calling the server or running the command again. That suppression starts only once the call
commits: a worker that dies between the call and the commit leaves it unrecorded, and
the rerun calls the server a second time. External delivery is therefore at least
once, and exactly-once delivery would still need provider idempotency/reconciliation. Single-worker and
shared-workspace restrictions still apply. Row locks prevent the event ingester
from changing a task while the worker claims it; they do not solve ownership loss
on database disconnect.

A completed job means the model run finished. Inspect effects and attempts to see
whether the requested action actually happened. SDK memory errors also need separate
artifact/recall checks. `activity` prints private content; do not share it indiscriminately.

## Verification and research scope

The integration gate covers event deduplication/coalescing, concurrent delivery,
actual SDK tool invocation, missing and global grants, read auditing, quiet hours,
stale execution, notification ordering, concurrent duplicate actions, pausing,
process-crash recovery after a committed notification, and the migration of a database
that still carried `allow_notify`. A fake stdio MCP server in `tests/` covers the
proxy path: an allow-listed read, a tool the config omits never reaching the model,
an ungranted external call the server never sees, a rerun answered from the stored
result, an approval-gated tool refused before the call, and the host variables the
server process does and does not receive. `test_tool_call_rules.py` tries every mix of
job, goal, grant, approval and argument states against the order of checks above. They
also check that the migrated schema leaves Alembic autogenerate nothing to propose.
These tests use PostgreSQL and an injected runner without paid model calls.

The CLI integration journey creates a goal, submits a calendar event and its
reschedule, runs the worker for each event, then checks the persisted job, brief,
notification and audit data through `jobs` and `activity`. It uses a real Docker
sandbox and drives the typed tools from a deterministic replacement for the SDK
model run. The notification check uses a fixed daytime clock at the executor
boundary; separate tests cover quiet hours.

The existing synthetic HUD benchmark continues to use its separate virtual-clock
world and action proposals. Its scores do not validate this operational path.
This milestone does not add remote event authentication, real connectors, a UI,
customizable quiet hours, automatic deferred notifications, goal editing/resume,
or an isolated learned-memory benchmark.

See the [live acceptance evidence](event-driven-acceptance.md) for the first real-model run.
