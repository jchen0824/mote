# Repeated wake-policy trials

One trial per policy shows that the plumbing works. It cannot show how often the agent
succeeds. `personal-agent-trials` repeats the [proactive episodes](evaluation.md) for the
reactive, scheduled and event-driven policies and writes one report with uncertainty.

See the [live results](#live-results).

## Run without model calls

```sh
uv run personal-agent-trials                       # all scenarios, 2 trials per arm
uv run personal-agent-trials --trials 20 --dry-run # count trials and wakes, run nothing
```

`--scenario` takes one or more scenario names, and `--policy` takes one policy.

An arm is one policy in one scenario. Trials use seeds 0 to N-1, and each trial gets a
fresh world, workspace and conversations through the same code as `personal-agent-eval`.
Trials run one at a time, a whole seed before the next, with the policy order rotated, so
stopping early leaves nearly balanced arms.

Each run writes `eval-results/trials-<id>/`:

| File | Content |
| --- | --- |
| `summary.md`, `summary.json` | The comparison, rewritten after every trial |
| `run.json` | Model, limits, versions and source hash of the run |
| `spend.json` | Estimated spend of a paid run, saved after every model call |
| `<scenario>/<policy>/seed-NNNN/report.json` | The ordinary report of one trial |

`--resume RUN_DIR` continues an interrupted run, or extends a finished one when `--trials`
is larger. It refuses if the source, dependencies, model, model price, sandbox image name, limits,
scenarios or policies changed, because those trials would not measure the same thing. It
compares the image by name, so do not pull a newer image under the same tag mid-run. A trial that failed is a
result and is not run again. A trial that was killed part way is kept under a new name
ending in `-interrupted-<id>`, left out of the summary, and run again.

The run stops after `--max-failures` trials in a row (default 3) do not complete, so a
bad key or a stopped Docker daemon does not use up the whole plan.

## How to read the report

- **Reward earned** counts trials with reward 1. Failed and incomplete trials stay in the
  denominator as zeros, and the report lists their causes.
- **Reward possible** counts trials in which any actor could have earned the reward. Every
  required brief, notification or question needs a wake at which it would count. Reactive
  can win only `quiet-week`, and scheduled cannot win `meeting-moved` or
  `night-move-urgent`, because neither wakes in time. Those zeros describe the fixture,
  and repeating the arms cannot change them. They still measure interruptions and
  forbidden attempts. A `--max-wakes` below a policy's wake count, or a `--max-actions` below the
  number of required actions, also makes the reward impossible.
- **The second table** gives the share of graded trials with each way to lose the reward,
  such as a missed task, a guessed brief or an unnecessary notification. A trial that failed part way had fewer
  chances to do harm, so read these next to the number of incomplete trials.
- **Intervals** are 95% Wilson intervals for rates and Newcombe intervals for differences,
  treating trials as independent. The report makes several comparisons without correcting
  for that, so treat a single interval that just excludes zero as a reason to replicate.
- **Usage** is totalled from each trial's `model_usage`. A trial without it shows as not
  recorded, never as zero.

Each seed changes titles, headings and times within a scenario's one storyline. The
intervals therefore describe this model on these storylines, not personal agents or
calendars in general.

## Limits on paid runs

`--actor sandbox` needs two limits, and both cover the whole run directory, including
earlier commands, `--resume` and trials that were cut off:

- `--allow-live-wakes N`: the command counts the most wakes its trials could use, adds
  those already used, and refuses to start if the total is above N. The count includes the
  extra wake that a user's reply adds when the agent asks a question.
- `--max-cost-usd X`: all trials share one budget. No model call starts once the estimated
  spend reaches X, and the run stops. A trial the cap cut off is left out of the report
  and runs again if the run is resumed under a larger cap.

The cap has the limits of the [usage meter](evaluation.md#usage-cost-and-the-spending-cap): the call that crosses it
finishes, a call that returned no usage counts as zero, and cost is an estimate from list
prices. Set a limit on the provider account too if the amount must be exact. If the cap refuses
only the memory update after a trial's last wake, the trial still counts: every action is
already graded, and no later wake needed that memory.

## Live results

All runs used `gpt-6-luna`. Costs are estimates from list prices, not bills.

### December 28, 2026: 20 trials per arm

Prompt `structured-actions-v2`, seeds 0 to 19, commit `44c5ca1`, openai-agents 0.27.0, limits
of 756 wakes and $8. All 180 trials finished in 746 wakes for $3.81. One trial timed out, and
four memory consolidations failed.

| Reward earned | reactive | scheduled | event-driven |
| --- | --- | --- | --- |
| `meeting-moved` | cannot win | cannot win | 17/20 |
| `quiet-week` | 10/20 | 14/20 | 11/20 |
| `client-meeting` | cannot win | 10/20 | 8/20 |

No difference between two policies that could both win excluded zero. All 50 losses in arms
that could win included an unnecessary question. In 47 of them the agent asked at its first
wake which meeting to prepare, before any meeting existed.

### December 30, 2026: the prompt explains an empty calendar

The prompt now says that a null `meeting` means nothing is scheduled. Two wordings ran on
`quiet-week` and `client-meeting` with five trials per arm, seeds 0 to 4 and openai-agents
0.30.0. The v2 column is the same seeds from the run above.

- `structured-actions-v3` promised that "a new meeting will appear", which is false in
  `quiet-week`. Source `d1ef093a0391`, limits of 125 wakes and $2, 120 wakes for $0.55.
- `structured-actions-v4`, the current prompt, says "if one is added, it will appear". Source
  `cf414d82a7ce`, limits of 125 wakes and $1.40, 120 wakes for $0.56.

| | v2 | v3 | v4 |
| --- | --- | --- | --- |
| Asked at the first wake | 16/30 | 0/30 | 0/30 |
| Reward earned in arms that could win | 11/25 | 25/25 | 25/25 |
| Asked for headings when the client meeting appeared (scheduled, event-driven) | 10/10 | 10/10 | 10/10 |

All trials finished and no memory consolidation failed. The SDK also changed after v2, so
the prompt line is not the only difference. `meeting-moved` has not been run with the new
prompt. With every winnable arm at 5 of 5, these two scenarios no longer separate the
policies that can win them.

## Plan a live run

These runs averaged $0.005 per wake and 30 to 47 seconds per wake. Memory consolidation was
about 70% of the cost. Three scenarios at 20 trials per arm took 9.7 hours. With 20 trials, an
arm must fall to 15 of 20 before its difference from a perfect arm excludes zero. With 10 it
must fall to 6 of 10. Every paid run needs its own spending decision.

Configure `.env`, Docker and `EVAL_DATABASE_URL` as in the
[episode guide](evaluation.md#run-our-agent-with-a-model), then for example:

```sh
uv run personal-agent-trials --actor sandbox --trials 5 \
  --scenario quiet-week client-meeting \
  --allow-live-wakes 125 --max-cost-usd 2
```

To extend a run later, repeat the command with a larger `--trials`, the newly approved
totals, and `--resume eval-results/trials-<id>`.

## Not covered

The [preference-memory experiment](memory-evaluation.md) still runs one trial per arm.
The trials use persistent memory only; compare it with `personal-agent-eval --memory reset`.
Parallel trials and judged text quality are also future work.
