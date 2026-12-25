---
name: verify-mote
description: Verify Mote's memory and proactive scenario CLIs after changes to packaging, scenarios, scoring, HUD integration, or live sandbox memory changes.
---

## Launch

From the Mote checkout, run `uv sync --locked --extra eval` with Python 3.12.
This installs both console entry points. The reference scenarios seed themselves
and run to completion from empty output directories. They require no daemon,
database, Docker, model credentials, or HUD account.

## Doctor

Run `.venv/bin/personal-agent-memory-eval --help && .venv/bin/personal-agent-eval --help`.
Both must exit zero and advertise the reference actor and HUD backend. If either
fails, check the current checkout and rerun Launch. The complete drive below
checks actual usability after this read-only diagnostic.

## Drive

Run `.agents/skills/verify-mote/verify.py` from the checkout. It invokes the installed
CLIs via subprocess for every journey in the [feature map](features/README.md).
A nonzero exit means inspect the printed evidence directory. Each invocation
gets private output and scratch directories. Finish dependency installation
before running concurrent drives against the same checkout.

### Live scenario validation

For the memory scenario in a cloud session, `python3 scripts/live_check.py` does the
setup below and reports passed, failed or not run; see
[dependency-update](../dependency-update/SKILL.md#4-live-model-check).

Select a scenario to run through the sandbox actor. Each wake can make paid model
calls, including memory consolidation. The memory scenario uses eight conversations. Launch Docker, configure `OPENAI_API_KEY`, `OPENAI_MODEL` and the usual
`DATABASE_URL` in the repo's .env, then run from the checkout:

```sh
docker compose up -d --wait postgres
docker pull python:3.12-slim
# Once, for a new dedicated evaluation database:
docker compose exec -T postgres createdb -U personal_agent mote_verify_eval
export EVAL_DATABASE_URL=postgresql+asyncpg://personal_agent:localdev@localhost:55432/mote_verify_eval
# Choose one:
.agents/skills/verify-mote/verify.py --live --scenario memory
.agents/skills/verify-mote/verify.py --live --scenario meeting-moved
.agents/skills/verify-mote/verify.py --live --scenario quiet-week
```

Docker runs the agent workspace and restores its snapshots. PostgreSQL stores SDK
conversation history. Compose provides a local PostgreSQL instance; a separate
PostgreSQL server also works, but the sandbox still needs a Docker daemon.

Meeting and quiet-week use the event-driven episode CLI and verify its action
ledger. The memory drive uses the installed memory CLI with `--actor sandbox --backend hud`.
The two recall probes must reproduce the original and revised ordered headings
in the persistent workspace and return empty answers in reset mode. The helper
checks the model field, both HUD rewards, saved sandbox state, and snapshot hashes
for all eight wakes. A mismatch exits nonzero. Inspect the recorded answers to
distinguish a recall miss from an incomplete run. One seed is an acceptance probe;
use the [multi-seed comparison](../../../docs/memory-evaluation.md#compare-main-and-a-reviewed-pr)
to investigate a regression across revisions.

## Evidence

Keep `eval-results/verify-mote-*/`. Each scenario includes the command, stdout,
stderr and exit code in transcript.txt, the CLI reports, and local HUD traces.
The helper checks the recorded recall answers or accepted action ledger alongside
the reported metrics. In reference mode it disables dotenv loading, removes model credentials from
the child environment and checks the reported actor, null model, and absence of
a sandbox workspace. These runs exercise the reference actor. To investigate a
real SDK memory regression, follow the separate, paid sandbox comparison in
[the memory guide](../../../docs/memory-evaluation.md#compare-main-and-a-reviewed-pr).
CI's HUD job retains these synthetic CLI artifacts with its test results.

## Cleanup

For the reference drive the helper removes its own temporary home on
success or failure. No service teardown is necessary. Reports stay in the
printed evidence directory. Confirm all four report.json files exist there
after the reference drive. Each live episode creates one report; live memory creates two. Their private sandbox
snapshots are retained under the printed evidence directory. Live sessions also
write to the dedicated evaluation database. Remove only resources created for
this drive: identify its Docker containers by the personal-agent.workspace label
under the printed directory, and drop the evaluation database only if you created
it exclusively for this run. Preserve reports, transcripts, and HUD traces.

## Helpers

`.agents/skills/verify-mote/verify.py` runs all three reference scenarios by default. Bare `--live` preserves the memory-only default. Use `--live --scenario all` for all three paid scenarios.
