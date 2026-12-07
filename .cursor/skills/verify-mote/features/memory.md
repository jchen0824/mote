# Preference revision

## Sub-features

Teach, recall, replace, and recall again in both workspace modes.

## How to get to it (user POV)

After Launch, run `.venv/bin/personal-agent-memory-eval --memory both --actor reference --backend hud --seed 0`.

## Driving it with the CLI

Run `.cursor/skills/verify-mote/verify.py` to execute this journey with isolated
output and retain its transcript. Read wakes 1 and 3 in each report. Both must return their corresponding expected headings in persistent mode and empty lists in reset mode. Inspect both HUD rewards and the local trace files.

## Gotchas

A zero CLI exit only proves completion. A reset reward of zero is expected. Real model recall requires the separate sandbox actor.
