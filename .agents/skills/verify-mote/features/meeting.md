# Meeting reschedule

## Sub-features

Respond to the changed calendar event using the latest brief preference.

## How to get to it (user POV)

After Launch, run `.venv/bin/personal-agent-eval --scenario meeting-moved --policy event-driven --actor reference --backend hud --seed 0`.

## Driving it with the CLI

Run `.agents/skills/verify-mote/verify.py` to execute this journey with isolated
output and retain its transcript. Inspect accepted prepare_brief records across distinct meeting revisions and confirm one useful task and reward 1. The trace shows the contributing wakes.

## Gotchas

The ledger is synthetic. An accepted simulated action does not deliver an external notification.

For a paid sandbox run, use `.agents/skills/verify-mote/verify.py --live --scenario meeting-moved` with the [live setup](../SKILL.md).
