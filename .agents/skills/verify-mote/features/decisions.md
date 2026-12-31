# Act, ask, notify or stay quiet

## Sub-features

Six scenarios where something stated earlier decides the right action:
`remembered-headings`, `muted-updates`, `night-move-urgent`, `night-move-wait`,
`client-meeting` and `project-notes`. See the [scenario table](../../../../docs/evaluation.md#scenarios).

## How to get to it (user POV)

After Launch, run `.venv/bin/personal-agent-eval --scenario muted-updates --policy event-driven --actor reference --backend hud --seed 0`,
or any other name above. Add `--memory reset` for the control that forgets between wakes.

## Driving it with the CLI

Run `.agents/skills/verify-mote/verify.py` to execute these journeys with isolated
output and retain their transcripts. It requires the exact number of accepted briefs,
notifications and questions for each scenario, one useful task and reward 1.

## Gotchas

With `--memory reset` a completed run and a zero reward are the expected result.

For a paid sandbox run, use `.agents/skills/verify-mote/verify.py --live --scenario muted-updates` with the [live setup](../SKILL.md).
A model that briefly re-prepares a correct brief scores reward 1 but fails the helper's
exact action count; read the ledger before calling that a regression.
