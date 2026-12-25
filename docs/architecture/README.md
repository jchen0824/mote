# How Mote runs a job

A **job** is a row in PostgreSQL describing work to do. A **worker** is the Python
process that picks up due jobs. An **SDK session** is the conversation history
for one job. One worker can handle many jobs in sequence. Each new job gets a
fresh conversation and access to the same personal workspace.

Suppose you ask Mote to keep a brief ready for a noon meeting. It prepares the
brief. Then the meeting moves to 10 AM. How does Mote know what to update, and
what can it remember from the first run?

## From a calendar change to a saved brief

The arrows show which modules import or expose other components. The CLI passes
the sandbox runner to the worker, so the worker can run a job without importing
the SDK itself. The cylinders list PostgreSQL tables visible in each module.
The shared `agent_jobs` table connects event ingestion and worker polling. The CLI
reads the tool registry and passes it to the runner, which builds the tools it names;
with no `MOTE_TOOLS` config that is the three default tools shown here.

<!-- generated: system -->
```mermaid
flowchart LR
    cli --> worker
    cli --> runtime
    cli --> control
    cli --> store
    cli --> tools
    worker --> store
    worker --> agent_approvals[("agent_approvals")]
    worker --> agent_jobs[("agent_jobs")]
    worker --> agent_paused_runs[("agent_paused_runs")]
    runtime --> control
    runtime --> store
    runtime --> tools
    control --> store
    control --> tools
    control --> agent_action_attempts[("agent_action_attempts")]
    control --> agent_approvals[("agent_approvals")]
    control --> agent_effects[("agent_effects")]
    control --> agent_event_jobs[("agent_event_jobs")]
    control --> agent_events[("agent_events")]
    control --> agent_goals[("agent_goals")]
    control --> agent_grants[("agent_grants")]
    control --> agent_jobs[("agent_jobs")]
    control --> agent_paused_runs[("agent_paused_runs")]
    store --> agent_approvals[("agent_approvals")]
    store --> agent_jobs[("agent_jobs")]
    store --> agent_paused_runs[("agent_paused_runs")]
    runtime --> RegisteredTools["Default tools<br/>notify<br/>read_goal<br/>save_brief"]
    runtime --> SandboxAgent
    runtime --> DockerSandboxClient
    runtime --> SQLAlchemySession
```
<!-- end: system -->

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
5. **Finish and inspect.** The runner hands over the answer and the job is marked
   completed. Closing the sandbox then runs memory consolidation and snapshot
   persistence. The worker holds the workspace lock until both finish, so the next
   job starts with the updated memory. Use `personal-agent jobs`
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

### When the meeting moves between saving and notifying

At 9 AM in Singapore, job A saves a brief for noon. Before it can notify you,
the meeting moves to 10 AM. The worker is still busy with A, but the control
plane can already accept the new revision. It checks each write against the
locked goal row, so A cannot announce the old time.

<!-- generated: stale-write -->
```mermaid
sequenceDiagram
    participant Calendar
    participant Control
    participant Worker
    participant Agent as Simulated agent
    Calendar->>Control: Revision 1, meeting at 12:00
    Note over Control,Worker: Job A enqueued
    Worker->>Agent: Job A, revision 1
    Agent->>Control: Job A save_brief
    Control-->>Agent: accepted
    Calendar->>Control: Revision 2, meeting at 10:00
    Note over Control,Worker: Job B enqueued
    Agent->>Control: Job A notify
    Control-->>Agent: denied_stale
    Worker->>Agent: Job B, revision 2
    Agent->>Control: Job B save_brief
    Control-->>Agent: accepted
    Agent->>Control: Job B notify
    Control-->>Agent: accepted
```
<!-- end: stale-write -->

The first brief stays in the history. Job B sees only revision 2 effects, so
it must save its own brief before notifying. The integration test runs the real
worker and control plane against PostgreSQL with a simulated agent. It checks
that the rejected attempt is audited and only B creates a notification record.
A change after a notification has committed cannot retract it.

Follow the [calendar walkthrough](../event-driven.md#try-it) to run this example
and inspect both commands. The [HUD meeting experiment](../evaluation.md) instead
drives a synthetic calendar and grades proposed actions in a simulated ledger.
It bypasses the job queue.

## What if you cancel a trip while the agent is working?

Suppose you ask Mote to propose a flight from Singapore to Tokyo and ask
before booking. The agent saves the itinerary. Then you cancel the trip and
run `personal-agent pause-goal` before the agent requests approval.

<!-- generated: tokyo-cancelled -->
```mermaid
sequenceDiagram
    participant Operator
    participant Control
    participant Agent as Simulated agent
    Note over Control,Agent: Tokyo flight proposal enqueued
    Agent->>Control: save_brief (flight itinerary)
    Control-->>Agent: accepted
    Operator->>Control: pause-goal (trip cancelled)
    Agent->>Control: notify (request booking approval)
    Control-->>Agent: denied_paused
```
<!-- end: tokyo-cancelled -->

The meeting example changed the revision. Here the revision stays the same,
but the goal is no longer active. The worker can finish, and the saved itinerary
remains in the history. PostgreSQL records the denied attempt without creating
a notification. The same test with the goal active creates one local approval
request. Mote has no airline connector or purchase tool. This test stops at
the local notification record.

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

## Regenerating the diagrams

Set up [test PostgreSQL](../../CONTRIBUTING.md) and export its
`TEST_DATABASE_URL` (the `/postgres` maintenance URL with database creation
permission). Run `make docs-architecture` and review the Markdown diff.
The [diagram tests](../../tests/test_architecture_docs.py) write only the marked
blocks. No model credentials are needed.

CI compares the system diagram during `make check` and the recorded sequences
during `make check-integration`. Module references do not establish call order.
Each trace covers one ordering of events. Review the prose and other
rescheduling outcomes when changing ownership or timing.
See the [design notes](../design.md) for the original choices and limitations.
