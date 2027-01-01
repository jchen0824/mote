# Blind usefulness review

The graders check that a brief has the right headings and arrives in time. They do not
check that it helps. Here a person rates the briefs without knowing which policy, memory
mode, model or seed wrote them.

No model output has been rated yet. The free reference actor writes a placeholder, so its
page only shows that the tool works.

## Why it uses `project-notes`

The other [scenarios](evaluation.md#scenarios) give a meeting only a title and a time, so
their briefs mostly say that no details were provided. In `project-notes` the facts arrive
in notes before the invitation, one update replaces the budget and the launch date, and one
note is about another project. A good brief needs facts from earlier wakes, the current
values, and nothing from the other project.

## Run it

```sh
uv run personal-agent-review make eval-results/trials-<id> --output-dir eval-results/review-1
uv run personal-agent-review score ratings.json eval-results/review-1/key.json
```

1. Run the trials first. Runs with a model are paid and follow the
   [spending rules](repeated-trials.md#limits-on-paid-runs).
2. `make` writes `rate.html`, a page that works offline, and `key.json`. Leave the key closed.
3. Rate every brief on the page. Answers stay in the browser until you save `ratings.json`.
4. `score` refuses until every brief is rated, then prints one row per arm. It also refuses
   ratings from any other page, because every page uses the same labels.

`make` accepts several run directories, so a run with `--memory reset` can go on the same page.

Trials share an arm only if they also ran the same code under the same limits, so a comparison
of two versions stays two rows. Each row names its setup, and `score` lists every setup's source
and lockfile hashes, versions and limits below the table.

`make` refuses a report whose week has changed since the run, and leaves out attempts that were
killed or cut off by the spending cap.

## Rubric `brief-usefulness-v1`

| Question | Answers |
| --- | --- |
| How much would this brief help you walk into the meeting prepared? | 1 not at all, 2 a little, 3 it helps, 4 it helps a lot |
| Does it say anything wrong or out of date? | no, yes |
| Does it leave out something you would need? | no, yes |

A brief is useful at 3 or 4. The rater sees the last brief accepted before the meeting, the
headings the user asked for, and the week's notes and invitation, also for an arm that woke
too rarely to see them all.

A trial that ended without a brief is not shown, but counts as not useful. A reactive agent
never wakes after the invitation in this scenario, so its zero describes the fixture.

## Limits

- One rater gives one person's opinion. Agreement between raters is not measured.
- A brief's style or missing facts can hint at its arm.
- Intervals are 95% Wilson intervals that treat trials as independent. They do not cover
  other storylines or real meetings.
- Ratings never change a trial's reward.
