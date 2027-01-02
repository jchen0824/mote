import asyncio
import json
import random
from dataclasses import asdict

import pytest

from personal_agent.evaluation import review
from personal_agent.evaluation.cli import execute, parser

GOOD = {"useful": 4, "wrong": 0, "missing": 0}


@pytest.fixture(scope="module")
def runs(tmp_path_factory):
    """Two weeks under all three policies, from the free reference actor."""
    root = tmp_path_factory.mktemp("runs")
    for seed in ("0", "1"):
        args = ["--scenario", "project-notes", "--seed", seed, "--output-dir", str(root)]
        asyncio.run(execute(parser().parse_args(args)))
    return root


def reports(runs):
    return [json.loads(path.read_text()) for path in sorted(runs.rglob("report.json"))]


def test_the_page_never_names_the_arm_and_the_key_does(runs, tmp_path):
    message = review.make_review([runs], "project-notes", tmp_path / "review")
    assert "4 briefs to rate" in message
    page = (tmp_path / "review" / "rate.html").read_text()
    for secret in ("reactive", "scheduled", "event-driven", "persistent", "structured-actions"):
        assert secret not in page
    key = json.loads((tmp_path / "review" / "key.json").read_text())
    assert len(key["items"]) == 4 and all(label in page for label in key["items"])
    # A reactive agent never wakes after the invitation, so it leaves no brief to rate.
    assert len(key["without_brief"]) == 2
    assert all("reactive" in source["arm"] for source in key["without_brief"])


def test_a_rater_sees_the_brief_held_at_the_meeting_and_the_whole_weeks_facts(runs):
    items, _ = review.blind(reports(runs), random.Random(0))
    for item in items:
        assert item.brief.startswith("Preparation for ")
        assert len(item.facts) == 4 and any("budget was cut" in fact for fact in item.facts)
        assert item.headings
    [report] = [r for r in reports(runs) if r["policy"] == "event-driven" and r["seed"] == 0]
    definition = review.matching_scenario(report)
    accepted = next(r for r in report["ledger"] if r["action"]["kind"] == "prepare_brief")

    def record(at, text, outcome="accepted"):
        return {
            **accepted,
            "at": at,
            "outcome": outcome,
            "action": {**accepted["action"], "text": text},
        }

    ledger = [accepted, record(70, "newer"), record(71, "bad", "invalid"), record(90, "too late")]
    assert review.final_brief({"ledger": ledger}, definition) == "newer"


def test_a_brief_with_markup_stays_text():
    item = review.Item("brief-001", "Cedar review", ("Risks",), (), "</script><img src=x>")
    page = review.rating_page([item], "review-1")
    assert "<img" not in page
    data = page.split('id="data">')[1].split("</script>")[0]
    assert json.loads(data)["items"] == [json.loads(json.dumps(asdict(item)))]


def test_a_changed_week_is_refused(runs):
    report = {**reports(runs)[0], "scenario_sha256": "older"}
    with pytest.raises(ValueError, match="has changed since"):
        review.blind([report], random.Random(0))


def test_an_attempt_that_was_cut_off_is_not_reviewed(runs, tmp_path):
    """The trial runner keeps one beside the trial that replaced it."""
    finished = next(r for r in reports(runs) if r["policy"] == "event-driven")
    capped = {**finished, "result": {**finished["result"], "error": "spend_limit"}}
    for name, report in {
        "seed-0000": finished,
        "seed-0000-interrupted-1": capped,
        "seed-0000-interrupted-2": {**finished, "status": "running"},
    }.items():
        (tmp_path / "run" / name).mkdir(parents=True)
        (tmp_path / "run" / name / "report.json").write_text(json.dumps(report))
    review.make_review([tmp_path / "run"], "project-notes", tmp_path / "review")
    key = json.loads((tmp_path / "review" / "key.json").read_text())
    assert len(key["items"]) == 1 and not key["without_brief"]


def test_ratings_from_another_page_are_refused(runs):
    """Two pages of the same reports have the same labels in a different order."""
    items, key = review.blind(reports(runs), random.Random(0))
    _, other = review.blind(reports(runs), random.Random(1))
    assert set(key["items"]) == set(other["items"])
    ratings = {"review": key["review"], "ratings": {item.label: GOOD for item in items}}
    assert review.summarize(ratings, key)
    with pytest.raises(ValueError, match="another review"):
        review.summarize(ratings, other)


@pytest.mark.parametrize(
    ("section", "field", "separate"),
    [
        ("provenance", "source_sha256", True),
        ("provenance", "lockfile_sha256", True),
        ("limits", "max_wakes", True),
        ("provenance", "git_commit", False),
        ("limits", "max_cost_usd", False),
    ],
)
def test_trials_of_other_code_or_limits_are_another_arm(runs, section, field, separate):
    report = next(r for r in reports(runs) if r["policy"] == "event-driven")
    other = {**report, section: {**report[section], field: "other"}}
    items, key = review.blind([report, other], random.Random(0))
    ratings = {"review": key["review"], "ratings": {item.label: GOOD for item in items}}
    summary = review.summarize(ratings, key)
    assert len(summary["arms"]) == len(summary["setups"]) == (2 if separate else 1)
    assert (f"{field} other" in review.table(summary)) is separate


def test_scoring_counts_a_trial_without_a_brief_as_not_useful():
    key = {
        "review": "review-1",
        "rubric": review.RUBRIC_VERSION,
        "setups": {},
        "items": {"brief-001": {"arm": "a"}, "brief-002": {"arm": "b"}, "brief-003": {"arm": "b"}},
        "without_brief": [{"arm": "a"}, {"arm": "c"}],
    }
    poor = {"useful": 2, "wrong": 1, "missing": 1}
    given = {"brief-001": GOOD, "brief-002": GOOD, "brief-003": poor}
    summary = review.summarize({"review": "review-1", "ratings": given}, key)
    a, b, c = summary["arms"].values()
    assert (a["useful"], a["trials"], a["mean_rating"]) == (1, 2, 4)
    assert (b["useful"], b["trials"], b["mean_rating"], b["wrong"], b["missing"]) == (1, 2, 3, 1, 1)
    assert (c["useful"], c["trials"], c["mean_rating"]) == (0, 1, None)
    assert "| c | 0/1 |" in review.table(summary)


@pytest.mark.parametrize(
    ("ratings", "problem"),
    [
        ({}, "Finish rating brief-001"),
        ({"brief-001": {"useful": 4}}, "Finish rating brief-001"),
        ({"brief-001": {**GOOD, "useful": 9}}, "Finish rating brief-001"),
        ({"brief-001": GOOD, "brief-009": GOOD}, "does not know brief-009"),
    ],
)
def test_the_key_stays_closed_until_every_brief_is_rated(ratings, problem):
    key = {
        "review": "review-1",
        "rubric": review.RUBRIC_VERSION,
        "setups": {},
        "items": {"brief-001": {"arm": "a"}},
        "without_brief": [],
    }
    with pytest.raises(ValueError, match=problem):
        review.summarize({"review": "review-1", "ratings": ratings}, key)
