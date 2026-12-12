# How Mote runs a job

A **job** is a row in PostgreSQL describing work to do. A **worker** is the Python
process that picks up due jobs. An **SDK session** is the conversation history
for one job. One worker can handle many jobs in sequence. Each new job gets a
fresh conversation and access to the same personal workspace.

Suppose you ask Mote to keep a brief ready for a noon meeting. It prepares the
brief. Then the meeting moves to 10 AM. How does Mote know what to update, and
what can it remember from the first run?

## From a calendar change to a saved brief

```mermaid
flowchart TD
    CLI["Local CLI: goal + event"] --> Control["Host: validate calendar revision"]
    Control -->|enqueue or update| Jobs[("agent_jobs")]
    Direct["Local CLI: enqueue"] --> Jobs
    Jobs -->|claim due job| Worker["Worker: personal-agent work"]
    Worker -->|job ID and prompt| Runner["Host: SandboxRunner"]
    Worker -->|status and result| Jobs
    Runner <-->|model requests and tool calls| API["OpenAI API"]
    Runner <-->|one conversation per job| Session[("PostgreSQL: SDK history")]
    Runner <-->|files, shell and memory| Workspace["Docker: personal workspace"]
    Workspace <-->|save and restore| Snapshots["Local workspace snapshots"]
    Runner -->|event jobs| Tools["read_goal, save_brief, notify"]
    Tools --> Executor["Host: check job, revision and grants"]
    Executor -->|read current goal| Goals[("agent_goals")]
    Control -->|update| Goals
    Executor -->|accepted changes| Effects[("agent_effects")]
    Executor -->|record attempts| Audit[("agent_action_attempts")]
```

The database symbols represent records in the same PostgreSQL database. The
arrows trace the flow of work and data. The worker polls PostgreSQL for due jobs.

1. **Set a standing goal.** The operator runs `personal-agent goal` for a calendar
   resource, specifies the brief headings and grants permission to notify. In
   this prototype the operator submits calendar JSON through `personal-agent event`.
   The [control module](../../src/personal_agent/control.py) records the event,
   updates the goal to revision 1 and queues job A in one transaction.
2. **Pick up job A.** The [worker](../../src/personal_agent/worker.py) takes the
   workspace advisory lock, marks the job running and commits before calling the
   runner. Run `personal-agent work --once` to process at most one job. The
   [continuous worker](../../src/personal_agent/cli.py) polls again after five
   seconds when idle. A scheduled `enqueue --at` enters the same queue directly.
3. **Run the agent.** The [sandbox runner](../../src/personal_agent/runtime.py)
   builds a SandboxAgent and a SQLAlchemySession named `task-<job-id>`. The host
   calls the model API and executes requested tools. One job can take several
   model calls. File and shell operations run in a Docker container with networking
   disabled. The host keeps the API key and handles database access.
4. **Save the brief.** For a bound event job the model can read the current goal,
   save a brief and request a notification. The host supplies the job identity
   and checks the current revision, permissions and deadline before accepting a
   write. A notification also needs a saved brief and must fall outside quiet
   hours. An accepted notification creates a local outbox record. External
   delivery is outside the prototype. Each accepted effect and its audit entry
   commit together.
5. **Finish and inspect.** Closing the sandbox runs memory consolidation and
   snapshot persistence. The worker saves the job result. Use `personal-agent jobs`
   to check execution and `personal-agent activity` to see what actually changed.
   A completed job can still have a denied tool attempt or a failed memory update.

## What happens when the meeting moves?

If job A finished, submitting revision 2 creates job B. It has a new conversation
and can read the revised start time from the goal. Saved workspace files may help
it recall preferences. The database determines which revision it may act on.

| When revision 2 arrives | What the operator should see |
| --- | --- |
| A is still queued | The new event updates A in place. One queued job remains. |
| A is running | A successor is queued. Further writes from the stale job are denied. |
| A has completed | B can save a new brief. The activity history retains A's effects. |
| The identical event is replayed | The original decision and job ID are returned. |

Follow the [calendar walkthrough](../event-driven.md#try-it) to run this example
and inspect both commands. The [HUD meeting experiment](../evaluation.md) instead
drives a synthetic calendar and grades proposed actions in a simulated ledger.
It bypasses the job queue.

## What survives a restart?

- **PostgreSQL** holds the [job queue](../../src/personal_agent/store.py), event
  records, effects, audit history and SDK conversations. Retrying a failed job
  reuses its ID and conversation. A new job starts a new conversation.
- **The workspace** spans jobs. Keep `.agent-data/sandbox.json` and
  `.agent-data/snapshots/` together. The [memory experiment](../memory-evaluation.md)
  checks whether a new conversation can recall a corrected preference.
- **Worker ownership** lasts only while the database session holds its advisory
  lock. After a crash the next worker can reclaim an interrupted job. Execution
  is at least once. A lost database connection can release the lock while sandbox
  work continues, so deploy one worker per personal workspace.

## Keeping the diagram current

`make check` checks the local links and compares the diagram's event tools and
named tables with the runtime. When changing ownership, retries, or storage,
walk through both revisions above and update the affected arrows and outcomes.
The [design notes](../design.md) cover the original choices and limitations.
