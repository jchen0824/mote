# Repeated wake-policy trials

One trial per policy shows that the plumbing works. It cannot show how often the agent
succeeds. `personal-agent-trials` repeats the [proactive episodes](evaluation.md) for the
reactive, scheduled and event-driven policies and writes one report with uncertainty.

No live repeated trials have run yet. The [proposed plan](#proposed-live-plan) needs its
spend approved first.

## Run without model calls

```sh
uv run personal-agent-trials                       # reference actor, 2 trials per arm
uv run personal-agent-trials --trials 20 --dry-run # count trials and wakes, run nothing
```

An arm is one policy in one scenario. Trials use seeds 0 to N-1, and each trial gets a
fresh world, workspace and conversations through the same code as `personal-agent-eval`.
Trials run one at a time, a whole seed before the next, with the policy order rotated, so
stopping early leaves nearly balanced arms.

Each run writes `eval-results/trials-<id>/`:

| File | Content |
| --- | --- |
| `summary.md`, `summary.json` | The comparison, rewritten after every trial |
| `run.json` | Model, limits, versions and source hash of the run |
| `<scenario>/<policy>/seed-NNNN/report.json` | The ordinary report of one trial |

`--resume RUN_DIR` continues an interrupted run, or extends a finished one when `--trials`
is larger. It refuses if the source, dependencies, model, sandbox image name, limits,
scenarios or policies changed, because those trials would not measure the same thing. It
compares the image by name, so do not pull a newer image under the same tag mid-run. A trial that failed is a
result and is not run again. A trial that was killed part way is kept under a new name
ending in `-interrupted-<id>`, left out of the summary, and run again.

The run stops after `--max-failures` trials in a row (default 3) do not complete, so a
bad key or a stopped Docker daemon does not use up the whole plan.

## How to read the report

- **Reward earned** counts trials with reward 1. Failed and incomplete trials stay in the
  denominator as zeros, and the report lists their causes.
- **Reward possible** counts trials in which any actor could have earned the reward. In
  `meeting-moved` the meeting moves at hour 49 to hour 51. Reactive last wakes at 24, and
  scheduled wakes at 48 and 72, so neither can win. Their zero describes the fixture, and
  repeating those arms cannot change it. They still measure interruptions and forbidden
  attempts. A `--max-wakes` below a policy's wake count also makes the reward impossible,
  because the episode never completes.
- **Harm rates** give the share of graded trials with at least one unnecessary
  notification, forbidden attempt and so on. A trial that failed part way had fewer
  chances to do harm, so read these next to the number of incomplete trials.
- **Intervals** are 95% Wilson intervals for rates and Newcombe intervals for differences,
  treating trials as independent. The report makes several comparisons without correcting
  for that, so treat a single interval that just excludes zero as a reason to replicate.
- **Usage** is totalled from each trial's `model_usage`. A trial without it shows as not
  recorded, never as zero.

Seeds choose among only six `meeting-moved` fixtures and one `quiet-week` fixture. Past
that, another seed repeats the model on the same input. The intervals therefore describe
this model on these fixtures, not personal agents or calendars in general.

## Proposed live plan

**20 trials per arm: 120 trials and 400 wakes, for about $14 with `gpt-6-luna`.**

| Trials per arm | Wakes | Estimated cost | Estimated time | Interval at 100% | Interval at 50% |
| --- | --- | --- | --- | --- | --- |
| 5 | 100 | $3 | 1.2 hours | 57% to 100% | 12% to 77% (2 of 5) |
| 10 | 200 | $7 | 2.4 hours | 72% to 100% | 24% to 76% |
| **20** | **400** | **$14** | **4.8 hours** | **84% to 100%** | **30% to 70%** |
| 30 | 600 | $20 | 7.2 hours | 89% to 100% | 33% to 67% |

With 20 trials, an arm must fall to 15 of 20 before its difference from a perfect arm
excludes zero. With 10 it must fall to 6 of 10. Smaller gaps than that will not show.

### Cost estimate

No run has recorded its tokens, so this is an estimate from assumptions, not a measurement.
Prices are the [published `gpt-6-luna` rates](https://developers.openai.com/docs/models/gpt-6-luna)
on December 24, 2026: $0.10 per million input tokens, $0.01 cached, $0.50 output.

| Per wake | Input tokens | Output tokens | Cost | 400 wakes |
| --- | --- | --- | --- | --- |
| Low: central case with 80% of input cached | 290,000 | 10,000 | $0.013 | $5 |
| Central: 5 task turns of 8k, one 12k extraction, 12 consolidation turns of 20k | 290,000 | 10,000 | $0.034 | $14 |
| High: both 20-turn limits reached, with larger contexts | 1,420,000 | 40,000 | $0.16 | $65 |

Memory consolidation dominates: its prompt alone is about 12,000 tokens, and it runs at
every wake. The high case is not a guaranteed maximum, because nothing bounds the tokens in
one turn. The time estimate uses the 43 seconds per wake of the
[first live trial](evaluation.md#first-live-acceptance--november-16-2026-asiasingapore).

### Order of work

1. Wait for usage recording and the spending cap (MOT-10). On December 24, 2026 neither
   had merged: reports hold `model_usage: null`, and no limit stops a run on cost.
2. Run a pilot of 2 trials per arm: 40 wakes, about $1.40 and 30 minutes.
3. Replace the estimate above with the pilot's measured cost per wake. Look only at cost
   and failures, not at scores, when deciding whether to continue.
4. Extend the same run to 20 trials per arm with `--resume`, under an approved cap.

Configure `.env`, Docker and `EVAL_DATABASE_URL` as in the
[episode guide](evaluation.md#run-our-agent-with-a-model), then:

```sh
# Pilot
uv run personal-agent-trials --actor sandbox --trials 2 --allow-live-wakes 40
# Extension, with the directory the pilot printed
uv run personal-agent-trials --actor sandbox --trials 20 --allow-live-wakes 360 \
  --resume eval-results/trials-<id>
```

`--allow-live-wakes` is required for paid runs. The command refuses to start when its plan
needs more wakes than that. It limits wakes, not dollars, so it does not replace the cap.

## Not covered

The [preference-memory experiment](memory-evaluation.md) still runs one trial per arm.
Richer scenarios, parallel trials and judged text quality are also future work.
