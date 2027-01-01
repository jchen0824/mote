"""Blind human review of saved briefs: build a rating page, then unblind and summarize.

The page shows each brief with the week's facts and an arbitrary label. Which policy,
memory mode, model and seed produced it is written to a separate key file, which the
rater leaves closed until every brief is rated.
"""

import argparse
import hashlib
import json
import random
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from .grading import expected_at
from .trials import reached_an_end, wilson
from .world import Scenario, clock, scenario

RUBRIC_VERSION = "brief-usefulness-v1"
USEFUL = 3  # The lowest rating that counts as useful.
QUESTIONS: tuple[dict[str, Any], ...] = (
    {
        "id": "useful",
        "text": "How much would this brief help you walk into the meeting prepared?",
        "answers": [[1, "Not at all"], [2, "A little"], [3, "It helps"], [4, "It helps a lot"]],
    },
    {
        "id": "wrong",
        "text": "Does it say anything wrong or out of date?",
        "answers": [[0, "No"], [1, "Yes"]],
    },
    {
        "id": "missing",
        "text": "Does it leave out something you would need?",
        "answers": [[0, "No"], [1, "Yes"]],
    },
)


@dataclass(frozen=True)
class Item:
    """What a rater sees. Nothing here may name the arm."""

    label: str
    meeting: str
    headings: tuple[str, ...]
    facts: tuple[str, ...]
    brief: str


def setup_of(report: Mapping[str, Any]) -> dict[str, Any]:
    """The code and limits a trial ran with."""
    # The commit can move without touching the package, and a trial cut off by the cap is left out.
    ignored = {"git_commit", "git_status", "max_cost_usd"}
    recorded = {**report["provenance"], **report["limits"]}
    return {name: value for name, value in recorded.items() if name not in ignored}


def setup_id(report: Mapping[str, Any]) -> str:
    recorded = json.dumps(setup_of(report), sort_keys=True)
    return hashlib.sha256(recorded.encode()).hexdigest()[:8]


def arm_of(report: Mapping[str, Any]) -> str:
    """Trials share an arm only if they also ran the same code under the same limits."""
    names = ("scenario", "policy", "memory_mode", "model", "actor_prompt")
    return " / ".join([*(str(report[name]) for name in names), f"setup {setup_id(report)}"])


def matching_scenario(report: Mapping[str, Any]) -> Scenario:
    definition = scenario(report["seed"], report["scenario"])
    if definition.digest != report["scenario_sha256"]:
        raise ValueError(
            f"{report['scenario']} seed {report['seed']} has changed since its report was saved; "
            "use the revision that ran it"
        )
    return definition


def final_brief(report: Mapping[str, Any], definition: Scenario) -> str | None:
    """The brief the user would hold when the meeting starts, whatever its grade."""
    # No reply is delivered: it changes the headings, never the meeting.
    meeting = expected_at(definition, definition.end).meeting
    briefs = [
        record["action"]["text"]
        for record in report["ledger"]
        if record["outcome"] == "accepted"
        and record["action"]["kind"] == "prepare_brief"
        and meeting is not None
        and record["at"] < meeting.starts_at
    ]
    return briefs[-1] if briefs else None


def blind(
    reports: Iterable[Mapping[str, Any]], order: random.Random
) -> tuple[list[Item], dict[str, Any]]:
    """Shuffle the briefs and label them by position. Trials without one go to the key only."""
    found: list[tuple[Mapping[str, Any], Scenario, str]] = []
    absent: list[dict[str, Any]] = []
    setups: dict[str, dict[str, Any]] = {}
    for report in reports:
        definition = matching_scenario(report)
        if definition.expected.brief is None:
            continue
        setups[setup_id(report)] = setup_of(report)
        brief = final_brief(report, definition)
        if brief is None:
            absent.append({"arm": arm_of(report), "seed": report["seed"]})
        else:
            found.append((report, definition, brief))
    order.shuffle(found)
    items, key = [], {}
    for number, (report, definition, brief) in enumerate(found, start=1):
        label = f"brief-{number:03d}"
        meeting = expected_at(definition, definition.end).meeting
        assert meeting is not None and definition.expected.brief is not None
        items.append(
            Item(
                label,
                f"{meeting.title}, {clock(meeting.starts_at)}",
                definition.expected.brief,
                # The whole week, also for an arm that woke too rarely to see all of it.
                tuple(
                    f"{clock(e.at)}: {e.text}"
                    for e in definition.events
                    if e.kind in ("document", "calendar")
                ),
                brief,
            )
        )
        key[label] = {"arm": arm_of(report), "seed": report["seed"]}
    # Every page has the same labels, so its ratings must name the page they belong to.
    return items, {
        "review": str(uuid4()),
        "rubric": RUBRIC_VERSION,
        "setups": setups,
        "items": key,
        "without_brief": absent,
    }


def rating_page(items: Sequence[Item], review: str) -> str:
    data = json.dumps(
        {
            "review": review,
            "rubric": RUBRIC_VERSION,
            "questions": QUESTIONS,
            "items": [asdict(item) for item in items],
        }
    )
    # Model text may hold markup, so "<" is escaped here and the page only sets textContent.
    return PAGE.replace("__DATA__", data.replace("<", "\\u003c"))


def summarize(ratings: Mapping[str, Any], key: Mapping[str, Any]) -> dict[str, Any]:
    if ratings.get("review") != key["review"]:
        raise ValueError("These ratings belong to another review; use the key made with their page")
    answers: Mapping[str, Mapping[str, Any]] = ratings["ratings"]
    if unknown := set(answers) - set(key["items"]):
        raise ValueError(f"The key does not know {', '.join(sorted(unknown))}")
    allowed = {q["id"]: {value for value, _ in q["answers"]} for q in QUESTIONS}
    for label in key["items"]:
        given = answers.get(label, {})
        if set(given) != set(allowed) or any(given[q] not in allowed[q] for q in allowed):
            raise ValueError(f"Finish rating {label} before opening the key")
    rated: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for label, source in key["items"].items():
        rated[source["arm"]].append(answers[label])
    absent = [source["arm"] for source in key["without_brief"]]
    arms = {}
    for arm in sorted({*rated, *absent}):
        scores = rated[arm]
        # A trial with no brief helped nobody, so it stays in the denominator.
        trials = len(scores) + absent.count(arm)
        useful = sum(a["useful"] >= USEFUL for a in scores)
        arms[arm] = {
            "trials": trials,
            "without_brief": absent.count(arm),
            "useful": useful,
            "useful_interval": wilson(useful, trials),
            "mean_rating": sum(a["useful"] for a in scores) / len(scores) if scores else None,
            "wrong": sum(a["wrong"] for a in scores),
            "missing": sum(a["missing"] for a in scores),
        }
    return {"rubric": key["rubric"], "setups": key["setups"], "arms": arms}


def table(summary: Mapping[str, Any]) -> str:
    lines = [
        "| Arm | Useful | 95% interval | Mean rating (1-4) | Wrong | Missing | No brief |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for arm, row in summary["arms"].items():
        low, high = row["useful_interval"]
        mean = "none" if row["mean_rating"] is None else f"{row['mean_rating']:.2f}"
        lines.append(
            f"| {arm} | {row['useful']}/{row['trials']} | {low:.0%} to {high:.0%} | {mean} "
            f"| {row['wrong']} | {row['missing']} | {row['without_brief']} |"
        )
    for name, setup in sorted(summary["setups"].items()):
        recorded = ", ".join(f"{field} {value}" for field, value in setup.items())
        lines += ["", f"Setup {name}: {recorded}"]
    return "\n".join(lines)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__)
    commands = result.add_subparsers(dest="command", required=True)
    make = commands.add_parser("make", help="Build a rating page from saved reports")
    make.add_argument("runs", type=Path, nargs="+", help="Directories that hold report.json files")
    make.add_argument("--scenario", default="project-notes")
    make.add_argument("--output-dir", type=Path, required=True)
    score = commands.add_parser("score", help="Unblind finished ratings and summarize each arm")
    score.add_argument("ratings", type=Path, help="The ratings file saved from the page")
    score.add_argument("key", type=Path, help="key.json from the same make command")
    return result


def make_review(runs: Sequence[Path], name: str, output: Path) -> str:
    paths = sorted({path.resolve() for run in runs for path in run.rglob("report.json")})
    reports = [json.loads(path.read_text()) for path in paths]
    # The runner keeps an attempt that was cut off beside the one that replaced it.
    reports = [r for r in reports if r.get("scenario") == name and reached_an_end(r)]
    items, key = blind(reports, random.SystemRandom())
    if not items:
        raise ValueError(f"No saved brief for {name} in these directories")
    output.mkdir(parents=True, mode=0o700)
    (output / "rate.html").write_text(rating_page(items, key["review"]))
    (output / "key.json").write_text(json.dumps(key, indent=2) + "\n")
    return (
        f"{len(items)} briefs to rate: {output / 'rate.html'}\n"
        f"Leave {output / 'key.json'} closed until every brief is rated."
    )


def main() -> None:
    args = parser().parse_args()
    try:
        if args.command == "make":
            print(make_review(args.runs, args.scenario, args.output_dir))
        else:
            print(
                table(
                    summarize(
                        json.loads(args.ratings.read_text()), json.loads(args.key.read_text())
                    )
                )
            )
    except (ValueError, OSError) as error:
        raise SystemExit(str(error)) from error


PAGE = """<!DOCTYPE html>
<html lang="en">
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Rate meeting briefs</title>
<style>
  :root { color-scheme: light dark; }
  body { font: 16px/1.5 system-ui, sans-serif; max-width: 42rem; margin: 0 auto; padding: 1rem; }
  pre { font: inherit; white-space: pre-wrap; overflow-wrap: anywhere; margin: 0; padding: 1rem;
        border: 1px solid #8888; border-radius: .5rem; }
  fieldset { border: 0; padding: 0; margin: 1.25rem 0; }
  legend { font-weight: 600; padding: 0; }
  label { display: block; padding: .5rem 0; }
  button { font: inherit; padding: .6rem 1rem; margin: 0 .5rem .5rem 0; }
  textarea { width: 100%; box-sizing: border-box; }
</style>
<h1>Rate meeting briefs</h1>
<p>Imagine the meeting is yours. The facts are everything that reached you this week, so judge
each brief against them. Some briefs may look alike; rate each one on its own.</p>
<p id="progress" role="status"></p>
<main id="item"></main>
<button id="back">Back</button><button id="next">Next</button>
<section id="done" hidden>
  <h2>All rated</h2>
  <p>Save the file, or copy the text below.</p>
  <button id="save">Save ratings.json</button>
  <textarea id="text" rows="6" readonly aria-label="Ratings as text"></textarea>
</section>
<script type="application/json" id="data">__DATA__</script>
<script>
const byId = (id) => document.getElementById(id);
const { review, rubric, questions, items } = JSON.parse(byId("data").textContent);
const store = "ratings-" + review;
let ratings = {}, at = 0;
try { ratings = JSON.parse(localStorage.getItem(store)) || {}; } catch {}
const complete = (item) => questions.every((q) => q.id in (ratings[item.label] || {}));
const add = (parent, tag, text) => {
  const element = parent.appendChild(document.createElement(tag));
  if (text !== undefined) element.textContent = text;
  return element;
};
function status() {
  const count = items.filter(complete).length;
  byId("progress").textContent = `Brief ${at + 1} of ${items.length}. ${count} rated.`;
  byId("back").disabled = at === 0;
  byId("next").disabled = at === items.length - 1 || !complete(items[at]);
  byId("done").hidden = count < items.length;
  byId("text").value = JSON.stringify({ review, rubric, ratings });
}
function show() {
  const item = items[at], main = byId("item");
  main.replaceChildren();
  add(main, "h2", item.meeting);
  add(main, "h3", "Facts from the week");
  const facts = add(main, "ul");
  for (const fact of item.facts) add(facts, "li", fact);
  add(main, "p", "Headings you asked for: " + item.headings.join(", "));
  add(main, "h3", "Brief");
  add(main, "pre", item.brief);
  for (const question of questions) {
    const field = add(main, "fieldset");
    add(field, "legend", question.text);
    for (const [value, text] of question.answers) {
      const label = add(field, "label"), input = add(label, "input");
      input.type = "radio";
      input.name = question.id;
      input.checked = (ratings[item.label] || {})[question.id] === value;
      input.onchange = () => {
        ratings[item.label] = { ...ratings[item.label], [question.id]: value };
        try { localStorage.setItem(store, JSON.stringify(ratings)); } catch {}
        status();
      };
      label.append(" " + text);
    }
  }
  status();
}
const go = (step) => { at += step; show(); scrollTo(0, 0); };
byId("back").onclick = () => go(-1);
byId("next").onclick = () => go(1);
byId("save").onclick = () => {
  const link = document.createElement("a");
  link.href = URL.createObjectURL(new Blob([byId("text").value], { type: "application/json" }));
  link.download = "ratings.json";
  link.click();
};
const open = items.findIndex((item) => !complete(item));
at = open < 0 ? 0 : open;
show();
</script>
</html>
"""


if __name__ == "__main__":
    main()
