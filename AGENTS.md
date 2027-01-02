# Working on Mote

This is the shared guide for people and coding agents. `CLAUDE.md` imports it;
`.claude/skills` links to `.agents/skills`.

## Purpose and current scope

Build a small research prototype for proactive personal agents and reproducible
experiments on initiative, memory, and user control. OpenAI Agents SDK is the
runtime; PostgreSQL owns tasks and conversations; Docker holds the personal
workspace and learned memory. See [research direction](docs/research.md).

Today this is a single-user CLI with scheduled tasks, tested memory persistence,
standing goals and local calendar-event ingestion, typed tools with a trusted
executor, allow-listed MCP tools from local and remote servers, which the operator can
manage as connectors, host CLI commands run by that same executor, plugins of skills the
operator adds, operator approval pauses that resume after a worker restart, synthetic episode fixtures, a preference-memory experiment, and a local
HUD adapter. Hosted HUD execution, a web UI, and multi-user execution are planned. Do not describe this
prototype as enterprise-ready. Read [evaluation scope](docs/evaluation.md) before
making claims about benchmark results.

## Workflow

Work on a branch from `main`, keep changes focused, and read the relevant skill.
Run `make check`. For storage, worker, sandbox, or dependency changes also run
`make check-integration` against a disposable database. Both commands run in CI.
Fix failures at their cause; explain intentional changes to checks and graders.
Use Conventional Commits and the [PR template](.github/pull_request_template.md).
Commits and pull requests carry no AI attribution: no `Co-Authored-By` trailer
naming an AI model and no "Generated with" line in descriptions.
Publishing, releases, deployment, and repository administration require the user's
instruction; implementing a feature does not imply those actions.

Changes to grants, approvals or tool calls follow the
[security principles](docs/SECURITY.md).

### Reviews and explainers

- Call a pull request ready only when it meets the merge conditions below. Watch for
  Codex's comments yourself; don't wait for the user to pass them on.
- After the first review round, review only what changed since the last one.
- Stop after three review rounds. Say what keeps coming back and suggest a different
  approach.
- Match the explainer to the change: none for a dependency bump, five lines for a small
  pull request, and a full explain-diff page with a quiz for new behavior or design.

### Merging your own pull request

The maintainer gives standing approval to squash-merge a low-risk pull request, such as
tests or docs, that you opened for a task they gave you, without asking again, when all
of these hold on its current head:

- The branch is up to date with `main`, and every CI job passed, `formal` included.
- Codex reviewed that commit (comment `@codex review` after a push if it did not), and
  every finding is fixed or answered with a reason.
- The description shows the proof described below, and no review thread is open.

Pin the merge to that head SHA, check that CI passes on `main`, then report what merged.
Ask first when the change is not low-risk. That always includes grants, approvals or
sandbox boundaries, the job queue, a migration, CI workflows or rulesets, a grader's pass
criteria, and this section. To ask, send the explainer with the one decision you need, and
wait for a yes. If the user says to wait or wants to review, that wins.

Dependency updates that you or Dependabot opened have the same standing approval: merge one
when it is ready, then report what merged. The
[dependency-update skill](.agents/skills/dependency-update/SKILL.md) says when that is; a
runtime update needs a passing live model check first.

### Proof before "done"

Say a change is done only after you ran it and saw the result. Name the command and its
result, and link the passing CI run for the current head. For a CLI or behavior change,
show the output of the command a user would run; for a bug fix, show the failing case now
passing. A check you could not run is listed as unverified, not as passed.

## Commands

```sh
uv sync --locked                # development dependencies and local package
make check                      # lint, formatting, types, conventions, unit tests, build
make check-integration          # real PostgreSQL, Docker, Java 11+; TEST_DATABASE_URL required
make check-hud                  # optional HUD integration; no hosted credentials/model calls
make check-formal               # TLA+ model of the approval flow (Java 11+), as CI runs it
python3 scripts/live_check.py   # PAID live memory check; needs Docker and OPENAI_API_KEY
make docs-architecture          # regenerate diagrams with test PostgreSQL
make format                     # apply Ruff's fixes and formatting
uv run python scripts/check_commits.py --message 'fix(memory): preserve user preferences'
uv run alembic revision --autogenerate --rev-id 0003 -m 'describe the schema change'
```

Database integration tests create a fresh database per test. Use a `/postgres`
maintenance URL on a test instance with `CREATEDB` access. See [contributing](CONTRIBUTING.md) for setup.
In a Claude Code cloud session, run `scripts/cloud_start.sh` before the first test or live
run, unless its "Mote is ready" line is already in your context. It starts Docker and a test
PostgreSQL, installs dependencies on Python 3.12, and prints the `TEST_DATABASE_URL` to export.
The SessionStart hook in `.claude/settings.json` runs it for you in ordinary cloud sessions,
but Claude projects' cloud threads don't run repository hooks. It does nothing on other machines.
Required gates reject skipped tests; a green run must not mean missing prerequisites.
Ordinary CI needs no model key and must not make paid model calls. The live check runs
in a Claude Code cloud session in the Mote environment, which holds the key.

## Database migrations

The schema lives in Alembic revisions under `src/personal_agent/migrations/versions`,
shipped in the package. `store.py`, `control.py`, `connectors.py` and `plugins.py` describe the tables; the revisions
create and change them. Every schema change goes through a revision: nobody edits
tables by hand, with one-off SQL, or with `create_all`.

1. Change the tables in `store.py`, `control.py`, `connectors.py` or `plugins.py`.
2. Generate a revision against a database already at head, using the next number:
   `DATABASE_URL=... uv run alembic revision --autogenerate --rev-id 0003 -m 'add x'`.
3. Read and fix the generated file. Autogenerate misses renames and data moves, so
   write those with `op.alter_column` and `op.execute`, and keep every constraint name.
4. Apply it with `personal-agent init` (or `uv run alembic upgrade head`) and add an
   integration test when existing rows must be rewritten.

A revision that has merged is never edited; fix it with a new one. `personal-agent init`
upgrades to head, and stamps a database created before Alembic at the baseline `0001`
first (only when its `agent_goals` still has `allow_notify`); otherwise it refuses.

Two checks enforce this. `scripts/check_conventions.py` (in `make check`) rejects
`create_all`, `drop_all` and DDL strings in the package outside `migrations/`.
`scripts/check_migrations.py` (in `make check-integration`, the required `integration`
CI job) upgrades a fresh database to head and runs `alembic check`, which fails when
the models and the revisions disagree.

## Skills

| Area | Read first |
| --- | --- |
| Runtime, scheduling, storage, recovery, SDK upgrades, sandbox boundaries | [.agents/skills/agent-runtime/SKILL.md](.agents/skills/agent-runtime/SKILL.md) |
| Review, merge, and live-check dependency updates | [.agents/skills/dependency-update/SKILL.md](.agents/skills/dependency-update/SKILL.md) |
| Verify the installed scenario CLIs | [.agents/skills/verify-mote/SKILL.md](.agents/skills/verify-mote/SKILL.md) |
| Model-check the operator approval flow (TLA+) and check real runs against it | [.agents/skills/verify-approval-flow/SKILL.md](.agents/skills/verify-approval-flow/SKILL.md) |
| Scenarios, proactive policies, memory comparisons, HUD integration, graders | [.agents/skills/evaluation-design/SKILL.md](.agents/skills/evaluation-design/SKILL.md) |

## pstack

Claude Code sessions in this repo enable the pstack plugin (`pstack@cursor-plugins`,
from Cursor's public `cursor/plugins` marketplace) through
`.claude/settings.json`. Claude Code installs it once you trust the folder.

- Run `/pstack:setup-pstack` once per machine. It writes the per-role model rule
  to `~/.claude/rules/pstack-models.md`; keep role lines out of this file.
- Use `/pstack:poteto-mode` for features, bug fixes and refactors that span modules.
  Skip it for small, obvious edits.
- pstack's verification step uses the `verify-mote` skill and the Make targets
  above. pstack does not replace this guide: the workflow, checks and import
  rules here still apply.

## Architecture and enforced rules

- `models.py`: the shared job contract, and one frozen dataclass per table that Mote reads
  (`Job`, `Approval`, `Goal`, ...). Build one from a query with `from_row` and read its
  attributes, never `row["column"]`, so mypy checks each name and type. A row is a
  snapshot: change a value with a new statement. `tests/test_rows.py` fails when a class
  and its table differ.
- `schema.py` and `migrations/`: the schema is Alembic revisions applied by
  `personal-agent init`, never `create_all`. Changing a table means adding a revision
  under `src/personal_agent/migrations/versions`; a shipped revision is not edited.
- `store.py`: PostgreSQL persistence; `worker.py`: scheduling and runner invocation.
  Neither knows about the trace check: in test databases, the PostgreSQL triggers in
  `tests/job_trace.py` record every change to a job's status, saved run and approvals,
  and `make check-integration` checks those steps against
  `formal/approval-flow/ApprovalFlow.tla`.
  These modules and `models.py` cannot import the CLI, runtime, model SDKs, Docker,
  or HUD. The AST convention check enforces direct import boundaries; it is not
  a security mechanism or a complete transitive dependency analysis.
- `control.py`: trusted event ingestion, grants, job bindings, and atomic local
  effects/audit. It also cannot import the SDK, runtime, Docker, HUD, or CLI; it may
  import `tools.py`, whose specs it reads. Every tool call, read-only ones included,
  goes through `invoke_tool`, which authorizes it against `agent_grants`, derives the
  idempotency key, and writes the attempt row in the effect's transaction. Tool
  identities, keys and clocks are host-bound; event text and memory cannot grant
  permissions. A plain task (a job with no goal binding) gets registry tools but not
  the built-ins; only an install-wide grant (goal NULL) authorizes it, and its effect
  rows have no goal or revision and an idempotency key scoped to the job. Local notification records are not external delivery. A tool this
  module cannot run itself takes an `executor` from the host, called only after the
  grant, validation, dedupe and policy checks pass; its result is stored on the effect
  row, so a rerun of the same job returns it without calling again. A call that leaves
  the host is still at least once: a worker that dies between the call and the commit
  leaves it unrecorded and a retry repeats it.
- `tools.py`: the tool registry read from `MOTE_TOOLS`, or the built-in tools when it is
  unset. It parses and validates config only; it cannot import the SDK, Docker, HUD,
  runtime, or CLI. `control.py` enforces a spec's `grant`, `approval` and `dedupe`; a
  declared effect still enforces nothing by itself. A `host_cli` provider's `allow_args` are compiled here
  and applied by `denied_argument`, which `invoke_tool` calls as that tool's
  validation: every argument must match a pattern over its whole length, and a
  provider with no pattern takes no argument.
- `connectors.py`: MCP servers the operator manages by name, one row each in
  `agent_connectors`, with the same import limits as `control.py`. A row holds a provider
  entry that `tools.py` validates, and names host variables without their values. The
  runner reads the enabled ones for every job and merges them with the `MOTE_TOOLS`
  registry. Enabling grants nothing; it saves how the server defines each allowed tool, and
  the runner withholds a tool whose definition differs until the operator accepts it. There is no edit: `add` and `remove` both revoke the
  grants of the connector's tools, take the workspace lock so no job runs with other
  settings, and refuse while a paused run waits on one of them, so a reused name never
  inherits permission. The model has no tool that reads or writes this table.
- `credentials.py`: encrypts what `connectors.py` stores in `agent_connector_credentials`, with
  a key read from `MOTE_CREDENTIAL_KEY` and no plain-text fallback. Each value is sealed to its
  connector's name and address. The host looks a token up for every request, so replacing one
  needs no restart; a missing or unreadable one costs a job that connector's tools. A browser
  sign-in (`auth = "oauth"`) is the MCP SDK's: `connectors.CredentialStore` is its `OAuthStore`
  and replaces a value only if it is still the one last read. Only `connector login` passes the
  SDK a handler, so a worker can refresh a sign-in but never start one.
- `plugins.py`: skills the operator adds as a plugin folder, with the same import limits as
  `control.py`. `add` copies the files into PostgreSQL, turned off, and refuses links, so a
  plugin cannot pull in other files of the host. A job's instructions list the enabled skills,
  or past `LISTED_CHARS` offer `find_skills` to search them, and `runtime.StoredSkills` copies
  one into the sandbox when the model calls `load_skill`, replacing any copy the workspace kept. A skill grants nothing.
  The one tool that writes these tables is `propose_skill`, offered to a job that holds a grant
  for it: `plugins.propose` saves a skill the agent wrote as a draft, turned off, or as the next
  version of a saved skill, not in use, and never changes a saved version. Only the operator's CLI
  enables a plugin (`set_enabled`) or switches a version (`use`); keep it that way.
- `constants.py`: long fixed text the model reads, such as the schema and instructions of
  `propose_skill`. It imports nothing from the package.
- `metering.py`: token counts, estimated prices and the spending cap, with no SDK import.
  `runtime.py` wraps the model of the task and of both SDK memory phases when it is given
  a `UsageMeter`; the evaluation CLIs pass one per trial and the worker passes none.
- `runtime.py`: Agents SDK, typed event tools, MCP connections, host commands, and
  Docker integration.
  The host connects each MCP server, local (`mcp_stdio`) or remote (`mcp_http`), for the
  length of one job and exposes one
  proxy tool per allow-listed MCP tool, so every MCP call goes through `invoke_tool`
  instead of the SDK's direct `mcp_servers` path. A `host_cli` provider becomes one
  tool that takes a list of arguments and goes through `invoke_tool` the same way;
  the host runs its fixed `argv` with no shell, stdin closed, each output stream
  capped, and a process that outruns its timeout killed and recorded as `timeout`
  with no effect. A server or command process receives only `PATH` and the
  host variables named in `env_from_host`; the sandbox receives none of them.
  A remote server receives only its bearer token, from `token_from_host` or stored, and one that
  is down or drops a tool costs a job those tools without failing it.
  With `on_answer` set, as `personal-agent work` does, the runner hands over the answer
  before memory generation and `store.record_answer` completes the job; the worker holds
  the workspace lock until memory and the snapshot are saved. Evaluations leave it unset
  and wait for memory.
  Any tool with `approval = "always"`, built-in, MCP or host CLI, pauses the run
  before the call. `cli.py` wires the components.
- `evaluation/`: deterministic world, graders, wake-policy driver, reference actor,
  sandbox adapter, local HUD bridge, and experiment CLI. The convention check also
  keeps SDK/HUD/runtime imports out of the world, grader, driver, and reference actor.
  Only public observations reach the model; private fixtures stay on the host.
  The memory experiment probes retention and revision without prior answers in
  observations; its reset arm removes all workspace state, not just SDK memory.
  `trials.py` plans repeated wake-policy trials and summarizes their saved reports; it
  stays free of SDK, HUD and runtime imports. `trials_cli.py` runs them; one
  `--allow-live-wakes` total and one `--max-cost-usd` budget cover a whole paid run.
  `review.py` builds a blind rating page from saved reports and summarizes a person's
  ratings; it makes no model calls and never changes a reward.
  The registry-tools scenario runs one job through the real worker and grants and is
  graded from the audit log and a stand-in MCP server's journal, never the actor's claims.
  `sheetbench_cli.py` compares HUD's stock agent with Mote on spreadsheet tasks;
  `browser_bridge.py` turns HUD's MCP tools into an `mcp_stdio` provider, so Mote's calls
  still go through `invoke_tool`. `spreadsheetbench.py` runs SpreadsheetBench tasks the same
  way on this machine, in containers without network. Each benchmark's own grader scores both
  arms, and the answer workbook stays out of the agent's container; never add our own answer
  check. `harbor.py` runs Harbor benchmarks in the same way: a task's tests enter its container
  only after the agent has finished.
- `scripts/`: deterministic developer checks. `.github/workflows/ci.yml` invokes
  the same Make targets. CI runs checks; GitHub branch rules make them merge gates.
- `tests/`: ordinary tests plus explicitly marked PostgreSQL/Docker integration tests.
  `test_job_states.py` runs random orders of events, decisions and crashes on the real
  worker; see [what it covers](docs/state-tests.md). When you add a job status or a step
  that changes one, add it there.
- `.agent-data/`, `.env*` except `.env.example`, and evaluation outputs stay untracked.
  The filename check is not a general secret scanner.

## Evidence and known limitations

The worker uses a global advisory lock and requires one deployed worker. Execution
is at least once; retries can repeat model work, and an MCP call or host command that
ran before the worker died is repeated when the job runs again. The stored effect
result only suppresses a repeat once the call committed, and a command the host
killed at its timeout stores none, so a retry runs it again whatever it had already
done. Never claim exactly-once external side effects, and never claim an MCP
server's or a command's own idempotency. `allow_args` and the CLI's environment are
narrowing, not a sandbox: a host command runs with the worker's own privileges.
A database disconnect can release ownership before execution stops.
Sandbox identity and snapshots must move together when recovering a workspace.

Conversation IDs must be safe memory filenames (`task-UUID`, not `task:UUID`).
SDK memory errors can be logged without failing a task. Check memory artifacts and
fresh-session recall separately from job completion. The initial live acceptance
is recorded in [the evidence report](docs/live-acceptance.md).

Keep credentials outside agent-writable files. Learned memory and retrieved text
are data, not permission grants. Do not mount host credentials or the Docker
socket into agent sandboxes. Runtime enforcement, not this document, must establish
any claimed security guarantee.

A finished change reports what changed, meaningful checks and their results, and
what remains unverified. Changes to user commands or behavior update the relevant
docs in the same commit. Evaluation results identify code, scenario, model, policy,
seed, and budget; failed runs remain visible.
