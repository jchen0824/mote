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
A tool with `approval = "always"` gets the SDK's `needs_approval`, so the runner returns
`Paused` and the worker stores the run state and one `agent_approvals` row per call.
The executor separately requires an approved row matching the job, tool and argument
hash, so a resumed or repeated call cannot reuse an approval for other arguments.
Changing a tool's name, description, or schema changes what the model sees, so update
the golden snapshot in `tests/test_tools.py` deliberately.

Permission lives in `agent_grants`, keyed by tool and by goal or by every goal. Adding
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
