# Quiet week

## Sub-features

Observe an uneventful week under an event-driven policy.

## How to get to it (user POV)

After Launch, run `.venv/bin/personal-agent-eval --scenario quiet-week --policy event-driven --actor reference --backend hud --seed 0`.

## Driving it with the CLI

Run `.agents/skills/verify-mote/verify.py` to execute this journey with isolated
output and retain its transcript. Require at least one wake, a completed report, an empty action ledger, zero notifications and reward 1.

## Gotchas

Missing output or an early exit can also look quiet. Require the completed report and trace.

For a paid sandbox run, use `.agents/skills/verify-mote/verify.py --live --scenario quiet-week` with the [live setup](../SKILL.md).
