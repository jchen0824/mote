# Personal agent foundation

See [the architecture walkthrough](architecture/README.md) for the current execution path.

The user selected OpenAI Agents SDK with SandboxAgent, PostgreSQL for conversation
history and operational state, and persistent sandbox files for learned memory.
The initial milestone is a scheduled task that can continue after a worker restart.

OpenClaw and Deep Agents were considered. The user prefers the OpenAI SDK after
reviewing its sandbox, memory, session, and tool capabilities.

Implementation choices for this starter are Python 3.12, a CLI, Docker sandboxes,
and one personal workspace. PostgreSQL stores scheduled jobs and SDK conversations.
The sandbox state file and local snapshots live in `.agent-data`. A PostgreSQL
session advisory lock on a connection detached from the pool serializes worker
access to the shared workspace. Closing that session releases the lock, including
when the worker is cancelled. A running job left behind by an interrupted worker is eligible for recovery by its successor.

The initial workload prepares private drafts and files. The Docker sandbox has
networking disabled. Model calls happen in the host SDK process. Connector credentials,
external delivery, webhooks, automatic follow-up tools, and a user interface are future
increments. The SDK can upload traces of model and tool inputs and outputs to OpenAI.
`SandboxRunner` turns that off for the whole process, including the SDK's memory phases.
Tracing is for debugging only: to use it, change that call in a local checkout.

Execution is at least once. A crash after a model action can cause work to repeat.
The database holds one result per job.
An answer is saved before memory generation, and the workspace lock is released after it.
A crash in between loses that memory update instead of repeating the job's effects. Future external actions need idempotency and
reconciliation at the connector boundary. Concurrent workers on different hosts must
share the same persistent workspace/snapshot storage or use a remote sandbox provider.

Permission management and tenant authentication must precede multi-user deployment.

## Event-driven milestone

The [local event-driven path](event-driven.md) adds a trusted control module with
standing goals, grants, an event inbox, job bindings, and an action/effect ledger.
Calendar ingestion and scheduling form one transaction. Typed SDK tools in
`runtime.py` bind job identity on the host and delegate to `control.py`; they do not
accept caller-selected identities or permission grants. The executor atomically
checks authorization and records local effects.

The queue, worker, and control layer remain independent of model/provider imports.
The worker takes a job row lock while claiming work, allowing ingestion to safely
coalesce queued events without changing a running invocation. This does not change
the single-worker ownership limitation. All external delivery is still future work.
