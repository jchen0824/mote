# Mote

See [how Mote runs a job](docs/architecture/README.md) for the architecture diagram and a meeting reschedule walkthrough.

Mote is a research prototype for proactive personal agents using OpenAI Agents SDK,
SandboxAgent, PostgreSQL conversations, and persistent sandbox memory. The research
focus is when an agent should act, ask, notify, or stay quiet. See the
[experiment design and HUD integration plan](docs/research.md).

Contributors and coding agents start with [AGENTS.md](AGENTS.md) and
[CONTRIBUTING.md](CONTRIBUTING.md). Repository skills guide runtime and evaluation
work; CI runs executable quality and architecture checks.

Mote currently retains the bootstrap `personal_agent` Python namespace and
`personal-agent*` commands; see [package naming](CONTRIBUTING.md#project-and-package-names).

## Run locally

Requirements are Python 3.12+, uv, Docker with its daemon running, and an OpenAI API
key with access to your chosen model. Run commands from this repository directory.

```sh
cp .env.example .env
# Set OPENAI_API_KEY and OPENAI_MODEL in .env.
uv sync --locked

docker compose up -d --wait postgres
docker pull python:3.12-slim
uv run personal-agent init
uv run personal-agent enqueue "Remember that I prefer concise updates. Draft a meeting preparation checklist."
uv run personal-agent work --once
uv run personal-agent jobs
```

Schedule a follow-up and keep the worker running to process due jobs.

```sh
uv run personal-agent enqueue "Use my preferences to draft a short meeting brief." --at "2026-12-01T09:00:00+08:00" --key meeting-brief-dec-1
uv run personal-agent work
```

Use an explicit `--at` value with a stable `--key` when retrying a submission. A
reused key must have exactly the same prompt and scheduled instant. Times must
include a timezone. Failed jobs remain visible and can be requeued with
`uv run personal-agent retry JOB_ID`.

## Tool registry

The agent's tools come from a registry instead of a hardcoded list. With `MOTE_TOOLS`
unset the agent keeps the built-in `read_goal`, `save_brief` and `notify` tools, which
is the behavior before the registry existed. Set `MOTE_TOOLS` to a TOML file to choose
a subset, and to declare the effect, approval, grant and dedupe policy of each tool.
See [the example config](docs/mote.tools.example.toml).

A worker with a bad config exits at startup, before any job runs.

## MCP servers

An `mcp_stdio` provider adds one MCP server that the host starts, and an `mcp_http`
provider adds a [remote one](#remote-servers). The host connects to it for the length of a
job, lists its tools, and gives the agent one proxy tool per name in `allow`, so a
tool the server offers but the config does not list never reaches the model. The
model-facing schema is the server's own `inputSchema`, and its description is the
server's text: treat both as data from the server.

Every proxied call goes through `control.invoke_tool` like a built-in one. It is
checked against `agent_grants`, deduplicated by the host-derived idempotency key,
and recorded in `agent_action_attempts` whether it is allowed or denied. Mote does
not hand the servers to the SDK's own `mcp_servers` path, so no MCP call bypasses
that gate. A tool whose config sets `approval = "always"` pauses the job before each
call and reaches the server only after the operator approves that call.

`env_from_host` names the host variables one server process receives, on top of a
minimal inherited environment such as `PATH`. Nothing else of the host environment
reaches it, the values never reach the sandbox or the audit log, and a missing
variable fails at startup naming the variable, not its value.

A tool with an effect records that effect with the server's result, so rerunning the
same job returns the stored result instead of calling the server again. A tool with
`effect = "none"` records no effect, so a rerun reads again on purpose. Delivery is
still at least once: a worker that dies between the call and its commit leaves the
call unrecorded, and the retry repeats it. Mote cannot know whether the server
already acted.

PostgreSQL cannot store a NUL character or half of a surrogate pair. Mote replaces them
with U+FFFD, and NaN or infinity with null, in every tool call's arguments and result
and in the job's answer, so none of them can lose a record or stop the queue.

### Remote servers

```toml
[[provider]]
id = "notes"
kind = "mcp_http"
url = "https://notes.example.com/mcp"
token_from_host = "NOTES_TOKEN"
allow = ["read_note", "send_note"]
```

`token_from_host` names the host variable that holds the bearer token; leave it out if the
server needs none. The host sends the token to the server and nowhere else: a redirect to
another host is not followed. The URL must use `https`, except on this machine, and may not
hold a user name or password. It is saved and listed as written, so do not put a key in its
query either. To replace this token, change the variable and restart the worker. A connector
can [store its token](#stored-tokens) instead, which needs no restart. Sign-in and token
refresh are not supported yet.

A remote server can fail without anything changing here, so it does not stop the worker. If
it cannot be reached or refuses the token when a job starts, the worker logs a warning and
the job runs without its tools; if it drops one allowed tool, the job runs without that one.
If the connection breaks during a call, that call is recorded as `failed_tool_error`, and the
server may still have acted on it. A job paused on one of the withheld tools does fail when it
resumes, and stops the worker: `retry` it once the server is back.

## Connectors

A connector is an MCP server you manage by name, kept in PostgreSQL instead of in the
`MOTE_TOOLS` file. A change applies from the next job, with no worker restart. Describe
the server in a TOML file with the fields of an `mcp_stdio` or `mcp_http` provider, without
the `[[provider]]` line:

```toml
id = "notes"
kind = "mcp_stdio"
command = "notes-mcp"
env_from_host = ["NOTES_TOKEN"]
allow = ["read_note", "send_note"]

[tools.send_note]
effect = "external"
approval = "always"
```

```sh
uv run personal-agent connector add notes.toml   # saved, but off
uv run personal-agent connector check notes      # connects once, lists its tools
uv run personal-agent connector enable notes     # checks again, saves the tool definitions, turns it on
uv run personal-agent grant notes__send_note --goal "$goal_id"
uv run personal-agent connector list
uv run personal-agent connector disable notes    # keeps its settings and grants
uv run personal-agent connector remove notes     # deletes both
```

`check` shows the policy each allowed tool gets, the tools the server offers that you
did not allow, and any allowed name it does not have. It also shows the server's own
`read_only_hint`. If that is `false` for a tool whose `effect` is `none`, set an effect:
a tool with no effect needs no grant.

Enabling a connector grants nothing. Its tools go through the same grants, approvals and
audit log as every other tool. There is no edit command, because a changed command or
allow list is a new thing to approve: remove the connector, which revokes its grants, and
add it again. `add` and `remove` are refused while any job is running, and while a paused
job waits on one of the connector's tools. `add` also clears grants that an old provider
with the same tool names left behind. A paused job whose connector is disabled fails when it
resumes; enable the connector and `retry` the job.

A grant names a tool, not what its server says about it. So `enable` saves each allowed
tool's description, inputs and `read_only_hint`, and prints them. If the server's answer
later differs, jobs run without that tool and the worker logs a warning. `connector check`
then lists what changed, old and new, with a `change_id`; accept it with
`connector enable notes --accept CHANGE_ID`. Your grants still apply afterwards. The id
covers exactly what you reviewed, so it fails if the server changes again. This catches a
change in what the server says, not in what its code does. A tool whose description
changes by itself, such as one that contains today's date, is withheld after every change.
Servers in the `MOTE_TOOLS` file are not checked this way.

Only the names of host variables are stored, so put a credential in `env_from_host` or
`token_from_host` and not in `args`, which `connector list` prints. The worker reads the value from its own
environment: a variable set only in the shell that ran `enable` is still missing there.
As with a server in the file, a job fails and the worker stops if the command of an enabled
`mcp_stdio` connector cannot start. A name may be used in the file or as a connector, not
both.

### Stored tokens

A remote connector can use a token that Mote stores, instead of one in the worker's
environment. Write `auth = "token"` in place of `token_from_host`:

```toml
id = "notes"
kind = "mcp_http"
url = "https://notes.example.com/mcp"
auth = "token"
allow = ["read_note", "send_note"]
```

```sh
openssl rand -hex 32                             # once: set it as MOTE_CREDENTIAL_KEY
uv run personal-agent connector add notes.toml
uv run personal-agent connector set-token notes  # asks for the token, or reads it from a pipe
uv run personal-agent connector enable notes
uv run personal-agent connector logout notes     # deletes the token, keeps the connector
```

Run `set-token` again to replace the token. The next request uses the new one, even in a job
that is already running. If the token is missing, cannot be read or is refused, jobs run
without the connector's tools and the worker logs why. Grants are not touched, so if the new
token belongs to another account, the tools you granted now act on that account.

The token is encrypted in PostgreSQL with `MOTE_CREDENTIAL_KEY`, which the worker and the CLI
must both have. A copy of the database does not reveal it; someone who controls the worker's
machine can still read it. The encryption also covers the connector's name and address, so a
changed address cannot be sent the old token. If you lose or change the key, save each token
again. `connector list` shows when a token was saved, never its value, and `remove` deletes it.
`logout` does not cancel a pasted token at the provider. Only connectors can store a token; a
server in the `MOTE_TOOLS` file cannot.

### Sign in with a browser

Many remote servers have you sign in instead of pasting a token. Write `auth = "oauth"`, set
`MOTE_CREDENTIAL_KEY` as above, and sign in once:

```sh
uv run personal-agent connector add notes.toml
uv run personal-agent connector login notes      # opens your browser; --no-browser if there is none
uv run personal-agent connector enable notes
uv run personal-agent connector logout notes     # cancels the sign-in and deletes it
```

`--no-browser` prints an address to open on another machine. After you sign in there, the last
page does not load; paste its full address back into the terminal.

Mote saves the sign-in encrypted, like a pasted token, and renews it when it expires. When
the provider ends it, jobs run without the connector's tools and the worker logs that you
need to run `connector login` again. `connector list` then shows `"sign_in": "ended"`. It
asks no server, so it says `active` until a job finds out otherwise.

`enqueue` and `jobs` also tell you when the sign-in of an enabled connector has ended. In a
terminal they ask whether to sign in now, and `y` opens your browser. In a script or a pipe they
only print the notice, on stderr. The worker never opens a browser. As with a new token, grants are not touched: they act on whichever account you
signed in with.

`logout` reports `"revoked": true` when the provider confirmed it canceled the sign-in. `remove`
deletes the sign-in without telling the provider, so run `logout` first. A provider that wants
each app registered by hand is not supported yet; `login` says so.

## Skills and plugins

A skill is a folder of instructions, and any files they need, that the agent opens when a
task calls for it. It has a `SKILL.md` in the open
[Agent Skills format](https://agentskills.io/specification). A plugin is a folder of skills
in the layout Claude Code uses, so a plugin written for it can often be added as it is:

```text
travel/
├── .claude-plugin/plugin.json   # optional: name, version, description
└── skills/
    └── plan-trip/
        ├── SKILL.md             # starts with its name and description
        └── scripts/cost.py      # optional files
```

```sh
uv run personal-agent plugin add ./travel     # copies its skills, but leaves them off
uv run personal-agent plugin enable travel
uv run personal-agent plugin list
uv run personal-agent plugin disable travel
uv run personal-agent plugin remove travel
```

`add` also takes the folder of a single skill. A change applies from the next job, with no
worker restart. Each job is told the name and description of every enabled skill, such as
`travel:plan-trip`, and copies a skill into its sandbox only when it decides to use it.
Once those descriptions pass 8,000 characters together, a job is told only how many skills there
are, and finds one with a `find_skills` search over names and descriptions. So enabling more
skills does not keep adding tokens to every job. The search uses English word forms, so a
description in another language matches only on the same words.

`add` saves a copy in PostgreSQL, so editing the folder later changes nothing: remove the
plugin and add it again. It prints each skill's files, the frontmatter fields Mote ignores, and
under `not_loaded` everything else in the plugin. Mote loads only skills: MCP servers, hooks,
commands and sub-agents are not loaded. Add an MCP server as a [connector](#connectors).
A skill that relies on one of those, or on files outside its own folder, will not fully work.
A plugin with a link in it, a skill over 500 files or 5 MiB, or a description over 1024
characters is refused.

A skill grants nothing. Its scripts run in the sandbox, which has no network, and a tool it
mentions needs the same grant and approval as before; `allowed-tools` is ignored. It is still
text the agent follows, so read a plugin from someone else before you enable it. Disabling or
removing one takes it out of the next job, but not out of what the agent already learned from
it: SDK memory may keep notes from a job that used it.

### Skills Mote writes

Mote can also write a skill, when you ask for one or when it judges that a task it just finished
will come again. It can do so once you allow it, for one goal or everywhere:

```sh
uv run personal-agent grant propose_skill --global
```

Each skill it writes is saved as a draft: a plugin of one skill, turned off, with the job that
wrote it under `written_by_job` in `plugin list`. No job can see or load a draft until you enable
it, so read it first and then turn it on or delete it:

```sh
uv run personal-agent plugin show weekly-report
uv run personal-agent plugin enable weekly-report
uv run personal-agent plugin remove weekly-report
```

`show` prints every file, and works for any plugin. A draft holds at most 20 files and 100,000
characters, and once 20 drafts wait, new versions included, Mote can add no more until you
decide. A draft may repeat something the task read, such as text from a web page, so read it as
you would a plugin from someone else. No check has yet shown how good a real model is at
choosing what to save.

### Versions of a skill

Ask Mote to change a skill and it saves a new version under the same name; it may also propose one
itself. This works for a skill of a plugin you added too, such as `travel:plan-trip`. The new
version waits, and jobs keep getting the one in use until you switch:

```sh
uv run personal-agent plugin list                               # the versions, and the one in use
uv run personal-agent plugin diff weekly-report 2               # what it changes in the one in use
uv run personal-agent plugin use weekly-report 2                # from the next job on
uv run personal-agent plugin use weekly-report 1                # go back
uv run personal-agent plugin remove weekly-report --version 2   # delete one that is not in use
```

A running job keeps the version it started with. A job that waits for your approval reads your
choices again when it continues: it keeps a copy it already loaded, and gets the version in use if
it loads the skill again. A saved version never changes, so what you read is what you switch to. `plugin enable` and
`disable` turn a whole plugin on and off and never switch versions. A new version replaces the
whole skill, so a file Mote leaves out is gone from it, and `diff` shows that as removed. Mote
writes text files only.

## Host CLI tools

The sandbox has no network, so a CLI that needs the network or a credential cannot
run in it. A `host_cli` provider runs one such command on the host instead. Offline
work stays in the sandbox image.

The provider id is the tool name. Its `argv` is a fixed prefix the operator writes,
and the model supplies only a list of arguments to append. There is no shell between
the two, so a quote, a pipe or `$(...)` in an argument reaches the program as text.

Each argument must match one of the provider's `allow_args` patterns over its whole
length, matched with `re.fullmatch`, so a prefix match is not enough and `.` does not
match a newline. A provider that lists no pattern accepts no arguments at all. An
argument that matches nothing is denied `denied_argument_not_allowed` inside
`control.invoke_tool`, which records the attempt before any process starts. An
unusable pattern fails at startup, like the rest of a bad config.

The process gets `PATH` and the variables named in `env_from_host`, and nothing else
of the host environment: not `HOME`, not a variable another provider names. Its
stdin is closed. Each of stdout and stderr is kept up to `max_output_bytes` and
decoded as UTF-8, replacing what does not decode with U+FFFD; the rest is read and
dropped so a chatty program cannot fill memory or wedge on a full pipe, and the result
sets `truncated` to `true`. That output is the tool's answer and is stored on its effect
row, so do not allow-list an argument that makes a program print a credential.

None of this is a sandbox. The command runs with the worker's own privileges, so
`argv`, `allow_args` and `env_from_host` are the whole boundary: keep the program
specific and the patterns narrow.

A command that outruns `timeout_s` is killed and reaped. That attempt is recorded as
`timeout` with no effect row, so a retry of the job may run it again. A command that
exits non-zero is a normal result instead: it ran, whatever it printed, so the result
carries `exit_code`, `stdout` and `stderr` and records its effect like any accepted
call. Delivery stays at least once, as it is for MCP.

CI runs a host CLI tool end to end in `tests/test_host_cli_e2e.py`: `init`, `goal`,
`grant`, `event` and `work` through the Docker sandbox, with a stand-in program on the
host. Only the model is scripted, so CI makes no paid model call; a live model run is
still a separate check.

## Tool grants

A registered tool still needs a grant before the agent may call it. Grants are rows
in `agent_grants`, one per tool, and each one covers a single goal or the whole
install: every goal and every plain task.

```sh
uv run personal-agent grant notify --goal "$goal_id"
uv run personal-agent grant notify --global
```

`personal-agent goal --notify` writes the same per-goal notify grant when it creates
the goal. Tools whose registry entry sets `grant = "none"`, such as `read_goal`, need
no grant. A call with no matching grant is denied as `denied_permission` and recorded
in `agent_action_attempts`, which also records read-only calls.

### Plain tasks

A plain task is a job from `personal-agent enqueue`, bound to no goal. It gets the
registry's MCP proxy tools and host commands, never the built-in `read_goal`,
`save_brief` and `notify`, which read and write goal state. A plain task may call a
tool whose registry entry sets `grant = "none"` (the default for `effect = "none"`),
and any other tool only under an install-wide grant:

```sh
uv run personal-agent grant notes --global
```

A grant for one goal never reaches a plain task, so the same call is denied as
`denied_permission`. Approvals apply to plain tasks as to any other job. A plain
task's effects carry its job ID and no goal or revision, and its idempotency key is
scoped to the job, so `personal-agent retry` answers a call the job already made from
the stored result instead of calling again. Another job with the same arguments is
another effect.

Databases created before grants existed keep `agent_goals.allow_notify`. Run
`uv run personal-agent init` to upgrade one: an existing database is stamped at the
baseline revision and upgraded, which turns every `allow_notify` goal into a notify
grant. Running it again changes nothing.

## Approvals

A tool whose registry entry sets `approval = "always"` pauses the run before each
call. The job moves to `waiting_approval`, its SDK run state is saved in
`agent_paused_runs`, and each paused call waits in `agent_approvals` with its tool
name and arguments. The worker skips the job until every call has a decision.

`APPROVAL_ID` is the UUID Mote makes for each request, as `personal-agent approvals`
lists it. The model provider's call id is kept on the row only to resume the saved
run; it is not the request's identity, and a provider may reuse it.

```sh
uv run personal-agent approvals
uv run personal-agent approve APPROVAL_ID
uv run personal-agent deny APPROVAL_ID
```

After the last decision the job is queued again, and the next worker resumes the
saved run, after a worker restart too. An approved call runs; a denied call never
runs, is recorded as `denied_by_operator`, and the model is told the operator
refused it. An approval covers one call: the resumed run hands the tool the approval
id of its own request, and the executor denies the call as `denied_approval_required`
unless that request is approved for this job, tool and arguments. Approving one call
never lets through an identical call the operator denied.

Each pause gets new requests. If the resumed run pauses again on a call id the
provider used before, that call waits for a new decision under a new approval id, and
the earlier decision stands.

## Schema migrations

`personal-agent init` applies the Alembic revisions in
[src/personal_agent/migrations](src/personal_agent/migrations), so it both creates a
new database and upgrades an old one. Revision `0001` is the schema this project had
before per-tool grants; `0002` adds `agent_grants` and the server-derived effect key;
`0003` adds approvals; `0004` lets an effect of a plain task have no goal or revision;
`0005` gives each pause its own approvals, so a provider call id is unique only
within one pause.

A database that already has Mote tables but no `alembic_version` table predates
Alembic. `init` stamps it at `0001` and upgrades from there, and refuses with a clear
error when its `agent_goals` table no longer matches that baseline. Stamping and
upgrading share one transaction, so a refusal leaves the database untouched.

Changing a table means adding a revision, not editing one that has shipped:

```sh
uv run alembic revision --autogenerate --rev-id 0003 -m "describe the change"
```

Autogenerate compares against `store.metadata` and `control.metadata` and ignores
every other table, so the SDK's own session tables are never proposed for removal.

## Storage and recovery

PostgreSQL holds jobs, results, and SDK conversation history. `.agent-data/sandbox.json`
holds the sandbox identity and snapshot metadata. `.agent-data/snapshots` holds
workspace snapshots, including the SDK memory directory. Back up the database and
the entire data directory together. Treat both as private user data.

All jobs use one personal workspace. Workers serialize through a database advisory
lock. Restarting the worker recovers a task left in `running`. Successful jobs are
excluded from subsequent runs. A task completes when its answer is saved, before
memory is updated, so a worker stopped during that update loses the update, not the
answer, and the task does not run again. Recovery can repeat an interrupted model invocation
or workspace edit. External exactly-once delivery is a future connector concern.
A lost database connection can release the lock before sandbox execution stops,
so this starter requires a single deployed worker for live use.

Sandbox closure runs SDK memory consolidation and persists its snapshot. Keep the
saved state and snapshots on the same host, or configure shared storage/provider
support before moving workers. The sandbox has networking disabled and exposes
filesystem and shell tools. The host SDK makes model requests and holds the API key.
`OPENAI_MODEL` is used for the task, memory extraction, and memory consolidation.
Consolidation allows up to 20 agent turns and adds model calls and latency after
the task response. `personal-agent jobs` shows the answer as soon as the task responds.
The worker keeps the workspace until memory and the snapshot are saved, so the next
task starts after that. If saving the workspace fails, the job stays `completed`, its
`error` names the failure, and the worker stops. The pinned SDK logs memory-generation errors without necessarily
failing the task, so a completed job alone does not prove memory was saved.

## Current scope

Includes a CLI, scheduled task queue, PostgreSQL SDK sessions, Docker sandbox
create/resume, SDK learned memory, and an event-driven path for standing meeting
goals. Local calendar events create or coalesce jobs; typed Python tools save
briefs and local notification records through a trusted, audited executor.
See the [event-driven walkthrough](docs/event-driven.md). Run `personal-agent init`
after upgrading to create its additional tables.

A TOML tool registry selects which of those tools the agent gets and records each
tool's declared effect and approval. It also adds stdio MCP servers and allow-listed
host commands, both of which the host runs through the same grants, dedupe and audit
log; HTTP MCP providers validate but do not run yet. Per-tool grants decide which
registered tools a goal or a plain task may actually call, and a tool that requires
approval pauses its job until the operator approves or denies the call.

Remote event ingestion, operator approval for tools that ask for it, HTTP MCP
servers, agent-created follow-ups, a permission UI, and multi-user management remain
future work.

The research CLI includes seven episodes that call for acting, asking, notifying or staying
quiet, three wake policies, a no-memory control, and a local HUD bridge. Run the
deterministic reference actor with
no API key, or select our sandbox runner for a paid model experiment:

```sh
uv run personal-agent-eval
uv run personal-agent-eval --scenario quiet-week
uv run personal-agent-eval --scenario muted-updates --memory reset
uv run --extra eval personal-agent-eval --backend hud
```

To repeat the episodes across seeds and compare the three policies in one report, run
`uv run personal-agent-trials`. See [repeated trials](docs/repeated-trials.md) for the
intervals it reports and the live results.

A separate [memory experiment](docs/memory-evaluation.md) tests preference retention
and revision across fresh conversations, comparing a persistent workspace with a
reset workspace. Run its deterministic fixture with `uv run personal-agent-memory-eval`.

The [registry-tools scenario](docs/evaluation.md#registry-tools-granted-and-denied-calls)
runs a job through the real worker and grants, and reports the MCP calls the host
allowed and denied from the audit log. Run its reference actor with
`EVAL_DATABASE_URL=... uv run personal-agent-tools-eval` against a fresh database.

See [evaluation setup and scoring](docs/evaluation.md) before interpreting results.
The reference actor validates the fixture; its scores are not model performance.

## Verification

```sh
make check
make check-hud
make check-formal   # TLA+ model of the approval flow; needs Java 11+
# Real PostgreSQL and Docker, against an isolated test instance. It then checks the
# steps those runs took against the TLA+ model, so it needs Java 11+ too:
TEST_DATABASE_URL=postgresql+asyncpg://USER:PASSWORD@localhost:PORT/postgres make check-integration
```

Each database-backed integration test creates and drops its own database. The
test role needs `CREATEDB`. Worker persistence tests use a deterministic runner
and require no API key.
Both gates reject skipped tests. The quality gate also runs Ruff formatting and
linting, mypy, repository conventions, and a package build. CI invokes these same
commands; [GitHub branch rules](CONTRIBUTING.md#making-ci-a-merge-gate) still need
configuration after the repository is published. No remote enforcement is claimed.

Verified locally with PostgreSQL 17 and Docker: job deduplication, scheduled-time
filtering, worker serialization, process-crash recovery, failed-job retry, SDK
conversation persistence, and sandbox snapshot restoration into a replacement
container. These checks use no model calls.

Live acceptance passed on November 16, 2026 (Asia/Singapore), using `gpt-6-luna`:
the SDK generated memory from a synthetic persona, and a fresh worker with a
separate conversation recalled all facts after restoring the workspace into a
replacement Docker container. See [live acceptance evidence](docs/live-acceptance.md).

See [design](docs/design.md) for architecture decisions.
