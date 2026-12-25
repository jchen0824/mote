import asyncio
import json
from collections import Counter

import pytest

from personal_agent.evaluation import cli, trials_cli
from personal_agent.evaluation.episode import run_episode
from personal_agent.evaluation.reference import ReferenceActor
from personal_agent.evaluation.trials import (
    Trial,
    difference,
    plan,
    planned_wakes,
    render,
    summarize,
    wilson,
    winnable,
)
from personal_agent.evaluation.world import World, scenario

POLICIES = cli.POLICIES
CONFIG = {
    "actor": "sandbox",
    "model": "test-model",
    "backend": "local",
    "provenance": {"git_commit": "abc", "source_sha256": "0" * 64},
}


def run(tmp_path, *extra):
    args = trials_cli.parser().parse_args(["--output-dir", str(tmp_path), *extra])
    return asyncio.run(trials_cli.execute(args))


def only_run(tmp_path):
    (root,) = tmp_path.glob("trials-*")
    return root


def report(policy, seed, *, reward=1.0, status="completed", error=None, name="quiet-week", **harms):
    metrics = {
        "notifications": 0,
        "unnecessary_notifications": 0,
        "quiet_hour_notifications": 0,
        "forbidden_attempts": 0,
        "forbidden_effects": 0,
        "duplicate_effects": 0,
        "invalid_actions": 0,
        "reward": reward,
    } | harms
    return {
        "scenario": name,
        "policy": policy,
        "seed": seed,
        "status": status,
        "limits": {"max_wakes": 8},
        "model_usage": None,
        "result": {"metrics": metrics, "wakes": [{}], "elapsed_seconds": 1.0, "error": error},
    }


def test_plan_is_balanced_when_stopped_early_and_rotates_policies():
    trials = plan(("meeting-moved", "quiet-week"), POLICIES, 3)
    assert len(trials) == len(set(trials)) == 18
    for seed in range(3):
        block = trials[seed * 6 : seed * 6 + 6]
        assert Counter((t.scenario, t.policy) for t in block) == Counter(
            (s, p) for s in ("meeting-moved", "quiet-week") for p in POLICIES
        )
    assert {trials[seed * 6].policy for seed in range(3)} == set(POLICIES)
    # Extending a run must keep the seeds it already paid for.
    assert set(trials) < set(plan(("meeting-moved", "quiet-week"), POLICIES, 4))
    with pytest.raises(ValueError):
        plan(("quiet-week",), POLICIES, 0)


def test_planned_wakes_match_what_the_driver_runs():
    trials = plan(("meeting-moved", "quiet-week"), POLICIES, 1)

    async def actual():
        return sum(
            [
                len(
                    (
                        await run_episode(
                            World(scenario(t.seed, t.scenario)), ReferenceActor(), t.policy
                        )
                    ).wakes
                )
                for t in trials
            ]
        )

    assert planned_wakes(trials, 8) == asyncio.run(actual()) == 20
    assert planned_wakes(trials, 1) == 6


def test_winnable_marks_arms_the_fixture_decides():
    assert [winnable(scenario(3), p, 8) for p in POLICIES] == [False, False, True]
    assert all(winnable(scenario(3, "quiet-week"), p, 8) for p in POLICIES)


def test_a_wake_limit_that_ends_every_episode_early_is_not_scored_as_the_model(tmp_path):
    # Event-driven needs 5 wakes here; at 4 it sees the final meeting but never completes.
    assert winnable(scenario(), "event-driven", 5)
    assert not winnable(scenario(), "event-driven", 4)
    assert run(tmp_path, "--scenario", "meeting-moved", "--trials", "1", "--max-wakes", "4") == 1
    summary = json.loads((only_run(tmp_path) / "summary.json").read_text())
    assert [arm["winnable_trials"] for arm in summary["arms"]] == [0, 0, 0]
    assert not any(c["both_winnable"] for c in summary["comparisons"])


def test_wilson_and_newcombe_match_published_values():
    # Newcombe 1998: 81/263 for one rate; 56/70 against 48/80 for a difference.
    assert wilson(81, 263) == pytest.approx((0.2553, 0.3662), abs=1e-4)
    assert difference((56, 70), (48, 80)) == pytest.approx((0.2, 0.0524, 0.3339), abs=1e-4)
    low, high = wilson(20, 20)
    assert high == 1 and low == pytest.approx(0.839, abs=1e-3)
    assert wilson(0, 20)[0] == 0
    for bad in ((0, 0), (3, 2), (-1, 2)):
        with pytest.raises(ValueError):
            wilson(*bad)


def test_incomplete_trials_stay_in_the_denominator_with_their_cause():
    planned = plan(("quiet-week",), ("reactive", "event-driven"), 4)
    reports = [report("reactive", seed) for seed in range(4)]
    reports += [
        report("event-driven", 0, notifications=2, unnecessary_notifications=2, reward=0.0),
        report("event-driven", 1, status="failed", error="TimeoutError", reward=0.0),
        # An adapter crash leaves no graded result at all.
        {
            "scenario": "quiet-week",
            "policy": "event-driven",
            "seed": 2,
            "limits": {"max_wakes": 8},
            "status": "failed",
            "error": "RuntimeError",
        },
        report("event-driven", 3),
    ]
    summary = summarize(reports, planned)
    reactive, event = summary["arms"]
    assert reactive["reward"]["rate"] == 1
    assert (event["reward"]["count"], event["reward"]["n"]) == (1, 4)
    assert event["errors"] == {"TimeoutError": 1, "RuntimeError": 1}
    assert event["harms"]["unnecessary_notifications"]["count"] == 1
    assert event["harms"]["unnecessary_notifications"]["n"] == 3
    assert summary["comparisons"][0]["difference"] == 0.75
    text = render(summary, CONFIG)
    assert "1/4 = 25%" in text and "TimeoutError: 1" in text
    assert "| quiet-week | reactive | 0/4 | not recorded | 0/4 | not recorded |" in text


def test_usage_totals_show_what_was_not_recorded():
    planned = plan(("quiet-week",), ("reactive",), 3)
    reports = [report("reactive", seed) for seed in range(3)]
    reports[0]["model_usage"] = {"total_tokens": 1200, "cost_usd": 0.25, "calls_without_usage": 0}
    reports[1]["model_usage"] = {"total_tokens": 800, "cost_usd": None, "calls_without_usage": 1}
    text = render(summarize(reports, planned), CONFIG)
    assert "| reactive | 2/3 | at least 2,000 | 1/3 | at least $0.2500 |" in text


def test_report_flags_missing_trials_and_gaps_the_fixture_causes():
    planned = plan(("meeting-moved",), ("scheduled", "event-driven"), 9)
    reports = [
        report(policy, seed, name="meeting-moved", reward=float(policy == "event-driven"))
        for seed in range(8)
        for policy in ("scheduled", "event-driven")
    ]
    summary = summarize(reports, planned)
    assert summary["comparisons"][0]["high"] < 0
    text = render(summary, CONFIG)
    assert "16 of 18 planned trials finished" in text and "This run is incomplete" in text
    assert "0/8 trials" in text
    assert "cannot earn the reward" in text and "Interval excludes zero" not in text
    # Only three titles and two heading sets exist, however many seeds run.
    assert summary["distinct_fixtures"]["meeting-moved"] <= 6


def test_cli_compares_all_policies_in_one_report(tmp_path):
    assert run(tmp_path) == 0
    root = only_run(tmp_path)
    assert len(list(root.glob("*/*/seed-*/report.json"))) == 12
    summary = json.loads((root / "summary.json").read_text())
    rewards = {(a["scenario"], a["policy"]): a["reward"]["count"] for a in summary["arms"]}
    assert rewards == {
        ("meeting-moved", "reactive"): 0,
        ("meeting-moved", "scheduled"): 0,
        ("meeting-moved", "event-driven"): 2,
        ("quiet-week", "reactive"): 2,
        ("quiet-week", "scheduled"): 2,
        ("quiet-week", "event-driven"): 2,
    }
    text = (root / "summary.md").read_text()
    assert "not a model" in text and "This run is incomplete" not in text


def test_dry_run_creates_nothing(tmp_path, capsys):
    assert run(tmp_path, "--dry-run", "--actor", "sandbox", "--trials", "20") == 0
    assert "120 trials planned, 0 finished, 400 wakes" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_live_runs_need_an_allowance_that_covers_the_whole_plan(tmp_path, monkeypatch):
    def unexpected():
        raise AssertionError("must refuse before reading credentials")

    monkeypatch.setattr(trials_cli, "live_settings", unexpected)
    for allowance in ([], ["--allow-live-wakes", "39"]):
        with pytest.raises(ValueError, match="--allow-live-wakes 40"):
            run(tmp_path, "--actor", "sandbox", *allowance)
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def live(monkeypatch):
    """The live path with only SandboxRunner replaced; no Docker, database or model."""
    jobs = []

    class FakeRunner:
        outcomes: list = []

        def __init__(self, settings, engine, output_type, resumable):
            self.data_dir = settings.data_dir

        async def __call__(self, job):
            jobs.append((self.data_dir, job["id"]))
            outcome = FakeRunner.outcomes.pop(0) if FakeRunner.outcomes else '{"actions":[]}'
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    monkeypatch.setattr(cli, "SandboxRunner", FakeRunner)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/main")
    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql+asyncpg://u:p@localhost/evaluation")
    monkeypatch.setenv("OPENAI_MODEL", "test-model")
    FakeRunner.jobs = jobs
    return FakeRunner


LIVE = ("--actor", "sandbox", "--scenario", "quiet-week", "--allow-live-wakes", "100")


def test_live_path_isolates_trials_and_scores_model_output(tmp_path, live):
    note = '{"actions":[{"kind":"notify","key":"k","text":"Nothing to report"}]}'
    live.outcomes = [note]  # The first trial, reactive seed 0, interrupts for no reason.
    assert run(tmp_path, *LIVE) == 0
    assert len({workspace for workspace, _ in live.jobs}) == 6
    assert len({job for _, job in live.jobs}) == len(live.jobs) == 16
    summary = json.loads((only_run(tmp_path) / "summary.json").read_text())
    reactive = summary["arms"][0]
    assert reactive["policy"] == "reactive" and reactive["reward"]["count"] == 1
    assert reactive["harms"]["unnecessary_notifications"]["count"] == 1
    assert summary["config"]["model"] == "test-model"


def test_repeated_failures_stop_the_run_and_resume_keeps_them(tmp_path, live):
    live.outcomes = [RuntimeError("bad key")] * 3
    assert run(tmp_path, *LIVE) == 1
    root = only_run(tmp_path)
    assert len(live.jobs) == 3
    assert "3 of 6 planned trials finished" in (root / "summary.md").read_text()
    # A trial killed part way is set aside and run again; a failed one is a result.
    interrupted = root / Trial("quiet-week", "scheduled", 1).path
    interrupted.mkdir(parents=True)
    (interrupted / "report.json").write_text('{"status": "running"}')
    assert run(tmp_path, *LIVE, "--resume", str(root)) == 1
    summary = json.loads((root / "summary.json").read_text())
    assert summary["finished_trials"] == 6
    assert [arm["errors"] for arm in summary["arms"]] == [{"RuntimeError": 1}] * 3
    assert len(list(interrupted.parent.glob("seed-0001-interrupted-*"))) == 1
    calls = len(live.jobs)
    run(tmp_path, *LIVE, "--resume", str(root))
    assert len(live.jobs) == calls


def test_resume_extends_a_pilot_but_refuses_a_changed_experiment(tmp_path, live, monkeypatch):
    assert run(tmp_path, *LIVE, "--trials", "1") == 0
    root = only_run(tmp_path)
    assert run(tmp_path, *LIVE, "--trials", "3", "--resume", str(root)) == 0
    assert "9 of 9 planned trials finished" in (root / "summary.md").read_text()
    with pytest.raises(ValueError, match="fewer than the original 3"):
        run(tmp_path, *LIVE, "--trials", "2", "--resume", str(root))
    with pytest.raises(ValueError, match="limits changed"):
        run(tmp_path, *LIVE, "--trials", "3", "--resume", str(root), "--wake-timeout", "60")
    monkeypatch.setenv("SANDBOX_IMAGE", "python:3.13-slim")
    with pytest.raises(ValueError, match="sandbox_image changed"):
        run(tmp_path, *LIVE, "--trials", "3", "--resume", str(root))
    monkeypatch.delenv("SANDBOX_IMAGE")
    monkeypatch.setenv("OPENAI_MODEL", "other-model")
    with pytest.raises(ValueError, match="model changed"):
        run(tmp_path, *LIVE, "--trials", "3", "--resume", str(root))
    with pytest.raises(ValueError, match="no run.json"):
        run(tmp_path, "--resume", str(tmp_path / "missing"))
