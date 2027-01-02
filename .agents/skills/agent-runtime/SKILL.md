---
name: agent-runtime
description: Use when changing personal-agent scheduling, PostgreSQL storage, sandbox execution, memory persistence, recovery, or SDK dependencies.
---

# Preserve execution and memory contracts

Read the affected module and [architecture decisions](../../../docs/design.md).
The queue accepts an injected runner so persistence tests do not need model calls.
Keep the SDK and Docker integration in `runtime.py`.

For concurrency or recovery changes, identify who owns the workspace and when that
ownership can be lost. Exercise a real process crash and PostgreSQL connection
behavior where relevant. A task retry is not proof that an external action did not
already occur; introduce idempotency at the action boundary before claiming it.

`tools.py` holds the tool registry: config parsing and policy as data, with no SDK,
Docker, HUD, runtime, or CLI import. Keep tool construction in `runtime.py`, and keep
authority on the host. `control.invoke_tool` is the only path from a tool to a local
effect; it reads the spec's `grant`, `approval` and `dedupe` and audits every call,
reads included. A declared effect is still a record of policy, not enforcement.
A tool with `approval = "always"`, built-in, MCP proxy or host CLI, gets the SDK's
`needs_approval`, so the runner returns `Paused` and the worker stores the run state
and one new `agent_approvals` row per call, keyed by a UUID Mote makes and tagged with
a new `pause_id`; the provider's call id is a reference, unique only within a pause.
On resume the runtime hands each approved call's tool its approval id, and the
executor requires that row to be approved for the job, tool and argument hash, so
neither another call's approval nor a reused call id lets a call through. The
`verify-approval-flow` skill model-checks this flow; run it when you change it.
Changing a tool's name, description, or schema changes what the model sees, so update
the golden snapshot in `tests/test_tools.py` deliberately.

An MCP tool is not an exception to that path. `runtime.mcp_tools` connects each
configured server, local or remote, for one job and builds one proxy tool per allow-listed name;
the proxy calls `control.invoke_tool` with an executor, so the grant, dedupe and audit
rules are unchanged, and the SDK's own `mcp_servers` path stays unused. A server's
tool descriptions and schemas are data from the server, and anything raised while a
server is connected arrives wrapped in an exception group. Keep host variables named
in `env_from_host` inside the server process, and a remote server's token
between the host and that server's origin: never in the sandbox, the registry, a
tool schema, an effect row or a log line. An external call that committed is
suppressed on a rerun by the stored effect result; one that did not is repeated.

A remote server fails for reasons the operator cannot fix, so losing one, or one of its
tools, must cost a job those tools and not stop the worker. A local server that cannot
start is a configuration error and still fails the job.

A connector is the same MCP provider stored in `agent_connectors` instead of the
file. `runtime.SandboxRunner` calls its `connectors` loader once per job, so keep that read
inside the job. A connector's name identifies one server: keep `add` and `remove` revoking
its grants and refusing while a run may still use those tool names, and do not add an in-place edit
without deciding what happens to grants and approvals given to the old settings. Its
`definitions` pin what the server said about each tool when the operator enabled it. A tool
that no longer matches must not reach the model, and a withheld tool must not fail the job,
or a server could stop the worker by rewording one. Anything new from the server that
reaches the model belongs in `runtime.tool_definition`.

A connector's stored token reaches the runtime as a lookup, `HttpServer.token`, and never as a
value in the registry. Call it for each request, keep `CredentialError` messages free of the
value, and treat an unusable token like a server that is down. A sign-in reaches it as
`HttpServer.store`. Never give the SDK an authorization handler in a job: only `login` may
start a sign-in, because a job has no operator to approve one.

A skill from `plugins.py` reaches the model as a name and description in its instructions, and
as files in the sandbox once it calls `load_skill`. The workspace outlives the job, so keep
replacing a loaded copy with the stored files, and keep calling `clear_skills` before a new run:
otherwise a disabled skill, or one the agent edited, comes back. Each job's copies are in its own
folder under `runtime.SKILLS_DIR`. Those of a paused job stay, because other jobs run while it
waits. `StoredSkills.load_skill` must answer an unknown name instead of raising, because an
exception there fails the job and stops the worker. Skills are instructions, never permission:
do not let anything in a plugin change a grant, an approval or the registry.

`propose_skill` saves a skill the agent wrote through `invoke_tool`. Keep drafts turned off, new
versions out of use, and both unchangeable: an agent that could enable a skill, or edit one the operator has read, could carry
instructions from an untrusted page into every later job. `propose` uses its own connection while
`invoke_tool` holds the job's row, so a foreign key from `agent_skills` to the job would deadlock.

A `host_cli` provider is the same path for a command the sandbox cannot run, because
its network is off. The host runs the provider's fixed `argv` with
`create_subprocess_exec`, so no shell sees an argument, with stdin closed and with
only `PATH` and the named host variables in its environment. The model may only
append arguments, and `tools.denied_argument` checks each against the compiled
`allow_args` as that tool's validation inside `invoke_tool`, so a refused argument
is audited and starts no process. Keep that check in the audited path, not in the
executor. A command killed at `timeout_s` is reaped and recorded as `timeout` with
no effect row; a non-zero exit is the program's own answer and records its effect.
Cap each output stream at `max_output_bytes`, drain the rest, and set `truncated`.

Permission lives in `agent_grants`, keyed by tool and by goal or by the whole install
(goal NULL). A plain task, a job with no goal binding, gets registry tools but not
the built-ins; only install-wide grants authorize it, and its effects are keyed by
`job:<id>` with no goal or revision. Keep goal grants from reaching plain tasks. Adding
a tool means adding its spec, its grant, and whatever per-tool validation and policy
checks `control.py` applies before it records an effect. Grants cannot be read or
written by the model. There is no `create_all`: `personal_agent.schema.migrate` applies
the Alembic revisions in `src/personal_agent/migrations`, so a column or constraint
change needs a new revision under `versions/` and a test that migrates the old shape.

For memory changes, check three separate outcomes: task result, consolidated memory,
and snapshot recovery. A completed job can coexist with a failed SDK memory phase.
The SDK derives memory filenames from conversation IDs. Preserve file-safe IDs and
the pinned-SDK regression until the integration changes deliberately.

Use `make check` and `make check-integration` with a disposable database. A storage-only
test does not validate live model behavior. Run paid acceptance only within the
user's authorized scope, use synthetic facts in an isolated workspace, and retain
results with explicit limitations. Report model and memory-generation costs when
available; do not print credentials or private prompts into shared logs.

Keep one deployed worker until per-agent ownership and failure handling exist.
A retry, async task, container, or lease alone is not a safety boundary.
