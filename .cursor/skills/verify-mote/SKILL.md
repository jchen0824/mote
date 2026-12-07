---
name: verify-mote
description: Verify Mote's memory and proactive scenario CLIs after changes to packaging, scenarios, scoring, or HUD integration.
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

Run `.cursor/skills/verify-mote/verify.py` from the checkout. It invokes the installed
CLIs via subprocess for every journey in the [feature map](features/README.md).
A nonzero exit means inspect the printed evidence directory. Each invocation
gets private output and scratch directories. Finish dependency installation
before running concurrent drives against the same checkout.

## Evidence

Keep `eval-results/verify-mote-*/`. Each scenario includes the command, stdout,
stderr and exit code in transcript.txt, the CLI reports, and local HUD traces.
The helper checks the recorded recall answers or accepted action ledger alongside
the reported metrics. It disables dotenv loading, removes model credentials from
the child environment and checks the reported actor, null model, and absence of
a sandbox workspace. These runs exercise the reference actor. To investigate a
real SDK memory regression, follow the separate, paid sandbox comparison in
[the memory guide](../../../docs/memory-evaluation.md#compare-main-and-a-reviewed-pr).
CI's HUD job retains these synthetic CLI artifacts with its test results.

## Cleanup

The helper waits for each CLI process and removes its own temporary home on
success or failure. No service teardown is necessary. Reports stay in the
printed evidence directory. Confirm all four report.json files exist there
after exit. Keep the shared checkout and virtual environment in place.

## Helpers

`.cursor/skills/verify-mote/verify.py` takes no arguments. It returns zero only
after checking the four expected reports and their nonempty local HUD traces.
