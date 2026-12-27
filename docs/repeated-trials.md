# Repeated wake-policy trials

One trial per policy shows that the plumbing works. It cannot show how often the agent
succeeds. `personal-agent-trials` repeats the [proactive episodes](evaluation.md) for the
reactive, scheduled and event-driven policies and writes one report with uncertainty.

No live repeated trials have run yet. See the [live plan](#live-plan).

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

## Live plan

**First a pilot: one trial per arm of `meeting-moved`, `quiet-week` and `client-meeting`.**
That is 9 trials and at most 38 wakes, for about $1.30 and 30 minutes with `gpt-6-luna`.
Its limits are 40 wakes and $5 in total. It measures the cost per wake, and one trial per
arm says nothing about which policy is better.

Anything larger needs a new spending decision, based on the pilot's measured cost. For
the same three scenarios:

| Trials per arm | Most wakes | Estimated cost | Estimated time | Interval at 100% | Interval at 50% |
| --- | --- | --- | --- | --- | --- |
| 5 | 189 | $6 | 2.3 hours | 57% to 100% | 12% to 77% (2 of 5) |
| 10 | 377 | $13 | 4.5 hours | 72% to 100% | 24% to 76% |
| 20 | 756 | $26 | 9 hours | 84% to 100% | 30% to 70% |

With 20 trials, an arm must fall to 15 of 20 before its difference from a perfect arm
excludes zero. With 10 it must fall to 6 of 10. Smaller gaps than that will not show. All
seven scenarios at 20 trials would need up to 1,708 wakes, about $58.

### Cost estimate

No run has recorded its tokens, so this is an estimate from assumptions, not a measurement.
Prices are the [published `gpt-6-luna` rates](https://developers.openai.com/docs/models/gpt-6-luna)
on December 24, 2026: $0.10 per million input tokens, $0.01 cached, $0.50 output.

| Per wake | Input tokens | Output tokens | Cost | 38 wakes |
| --- | --- | --- | --- | --- |
| Low: central case with 80% of input cached | 290,000 | 10,000 | $0.013 | $0.50 |
| Central: 5 task turns of 8k, one 12k extraction, 12 consolidation turns of 20k | 290,000 | 10,000 | $0.034 | $1.30 |
| High: both 20-turn limits reached, with larger contexts | 1,420,000 | 40,000 | $0.16 | $6, stopped at $5 |

Memory consolidation dominates: its prompt alone is about 12,000 tokens, and it runs at
every wake. The time estimate uses the 43 seconds per wake of the
[first live trial](evaluation.md#first-live-acceptance--november-16-2026-asiasingapore).

### Run it

Configure `.env`, Docker and `EVAL_DATABASE_URL` as in the
[episode guide](evaluation.md#run-our-agent-with-a-model), then:

```sh
uv run personal-agent-trials --actor sandbox --trials 1 \
  --scenario meeting-moved quiet-week client-meeting \
  --allow-live-wakes 40 --max-cost-usd 5
```

To extend the pilot later, repeat the command with a larger `--trials`, the newly approved
totals, and `--resume eval-results/trials-<id>`. Decide from its cost and failures, not
its scores.

## Not covered

The [preference-memory experiment](memory-evaluation.md) still runs one trial per arm.
The trials use persistent memory only; compare it with `personal-agent-eval --memory reset`.
Parallel trials and judged text quality are also future work.
