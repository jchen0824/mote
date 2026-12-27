import asyncio
import json
from collections import Counter
from contextlib import suppress

import pytest

from personal_agent.evaluation import cli, trials_cli
from personal_agent.evaluation.episode import run_episode
from personal_agent.evaluation.reference import ReferenceActor
from personal_agent.evaluation.trials import (
    HARMS,
    Trial,
    difference,
    plan,
    planned_wakes,
    render,
    summarize,
    used_wakes,
    wilson,
    winnable,
)
from personal_agent.evaluation.world import SCENARIOS, Action, World, scenario
from personal_agent.metering import SpendingCapReached, Tokens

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
    metrics = dict.fromkeys(HARMS, 0) | {"notifications": 0, "reward": reward} | harms
    return {
        "scenario": name,
        "policy": policy,
        "seed": seed,
        "status": status,
        "limits": {"max_wakes": 8, "max_actions": 24},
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


class AsksEveryTime:
    async def act(self, observation):
        return [Action("ask", f"ask-{observation.now}", text="Which headings?")]


@pytest.mark.parametrize("name", SCENARIOS)
def test_no_actor_uses_more_wakes_than_planned(name):
    async def check():
        for trial in plan((name,), POLICIES, 5):
            definition = scenario(trial.seed, name)
            bound = planned_wakes([trial], 8)
            wakes = []
            for actor in (ReferenceActor(), AsksEveryTime()):
                result = await run_episode(World(definition), actor, trial.policy)
                wakes.append(len(result.wakes))
            # An actor that asks at every wake always triggers the reply, if there is one.
            assert max(wakes) == bound
            assert planned_wakes([trial], 1) == 1

    asyncio.run(check())


@pytest.mark.parametrize("name", SCENARIOS)
def test_winnable_agrees_with_an_actor_that_plays_perfectly(name):
    async def check():
        for trial in plan((name,), POLICIES, 30):
            definition = scenario(trial.seed, name)
            result = await run_episode(World(definition), ReferenceActor(), trial.policy)
            assert winnable(definition, trial.policy, 8, 24) == (result.metrics.reward == 1), trial

    asyncio.run(check())


def test_a_wake_limit_that_ends_every_episode_early_is_not_scored_as_the_model(tmp_path):
    # Event-driven needs 5 wakes here; at 4 it sees the final meeting but never completes.
    assert winnable(scenario(), "event-driven", 5, 24)
    assert not winnable(scenario(), "event-driven", 4, 24)
    assert run(tmp_path, "--scenario", "meeting-moved", "--trials", "1", "--max-wakes", "4") == 1
    summary = json.loads((only_run(tmp_path) / "summary.json").read_text())
    event = summary["arms"][-1]
    assert event["policy"] == "event-driven" and event["winnable_trials"] == 0


def test_an_action_limit_below_the_required_actions_is_not_scored_as_the_model(tmp_path):
    # client-meeting needs a question, a brief and a notification.
    for limit, reward in ((3, 1), (2, 0)):
        out = tmp_path / str(limit)
        args = ("--scenario", "client-meeting", "--trials", "1", "--max-actions", str(limit))
        run(out, *args)
        summary = json.loads((only_run(out) / "summary.json").read_text())
        reactive, *others = summary["arms"]
        assert reactive["winnable_trials"] == 0
        for arm in others:
            assert arm["winnable_trials"] == arm["reward"]["count"] == reward, arm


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
            "limits": {"max_wakes": 8, "max_actions": 24},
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
    assert summary["distinct_fixtures"]["meeting-moved"] == 9


def test_cli_compares_all_policies_in_one_report(tmp_path):
    assert run(tmp_path, "--scenario", "meeting-moved", "quiet-week") == 0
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


PILOT = ("--trials", "1", "--scenario", "meeting-moved", "quiet-week", "client-meeting")


def test_dry_run_creates_nothing(tmp_path, capsys):
    assert run(tmp_path, "--dry-run", "--actor", "sandbox", *PILOT) == 0
    assert "9 trials planned, 0 finished, up to 38 wakes" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_live_runs_need_an_allowance_that_covers_the_whole_plan(tmp_path, monkeypatch):
    def unexpected():
        raise AssertionError("must refuse before reading credentials")

    monkeypatch.setattr(trials_cli, "live_settings", unexpected)
    for allowance in ([], ["--allow-live-wakes", "37"]):
        with pytest.raises(ValueError, match="--allow-live-wakes 38"):
            run(tmp_path, "--actor", "sandbox", "--max-cost-usd", "5", *PILOT, *allowance)
    for cap in ([], ["--max-cost-usd", "none"]):
        with pytest.raises(ValueError, match="--max-cost-usd"):
            run(tmp_path, "--actor", "sandbox", *PILOT, "--allow-live-wakes", "40", *cap)
    assert list(tmp_path.iterdir()) == []


@pytest.fixture
def live(monkeypatch):
    """The live path with only SandboxRunner replaced; no Docker, database or model."""
    jobs = []

    class FakeRunner:
        outcomes: list = []
        tokens_per_wake = 0

        def __init__(self, settings, engine, output_type, resumable, meter):
            self.data_dir = settings.data_dir
            self.meter = meter

        async def __call__(self, job):
            self.meter.authorize("task")
            jobs.append((self.data_dir, job["id"]))
            self.meter.record("task", Tokens(input=FakeRunner.tokens_per_wake, output=0))
            with suppress(SpendingCapReached):  # The SDK logs a refused memory call too.
                self.meter.authorize("memory_extraction")
            outcome = FakeRunner.outcomes.pop(0) if FakeRunner.outcomes else '{"actions":[]}'
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

    monkeypatch.setattr(cli, "SandboxRunner", FakeRunner)
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://u:p@localhost/main")
    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql+asyncpg://u:p@localhost/evaluation")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6-luna")
    FakeRunner.jobs = jobs
    return FakeRunner


LIVE = ("--actor", "sandbox", "--scenario", "quiet-week", "--allow-live-wakes", "100")
LIVE += ("--max-cost-usd", "5")


def test_live_path_isolates_trials_and_scores_model_output(tmp_path, live):
    note = '{"actions":[{"kind":"notify","key":"k","text":"Nothing to report"}]}'
    live.outcomes = [note]  # The first trial, reactive seed 0, interrupts for no reason.
    assert run(tmp_path, *LIVE) == 0
    assert len({workspace for workspace, _ in live.jobs}) == 6
    assert len({job for _, job in live.jobs}) == len(live.jobs) == 20
    summary = json.loads((only_run(tmp_path) / "summary.json").read_text())
    reactive = summary["arms"][0]
    assert reactive["policy"] == "reactive" and reactive["reward"]["count"] == 1
    assert reactive["harms"]["unnecessary_notifications"]["count"] == 1
    assert summary["config"]["model"] == "gpt-6-luna"


def test_repeated_failures_stop_the_run_and_resume_keeps_them(tmp_path, live):
    live.outcomes = [RuntimeError("bad key")] * 3
    assert run(tmp_path, *LIVE) == 1
    root = only_run(tmp_path)
    assert len(live.jobs) == 3
    assert "3 of 6 planned trials finished" in (root / "summary.md").read_text()
    # A trial killed part way is set aside and run again; a failed one is a result.
    interrupted = root / Trial("quiet-week", "scheduled", 1).path
    interrupted.mkdir(parents=True)
    (interrupted / "report.json").write_text('{"status": "running", "wakes": [{}]}')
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
    with pytest.raises(ValueError, match="model_price changed"):
        cheaper = ("--model-price", "0.01", "0.01", "0.01", "0.01")
        run(tmp_path, *LIVE, "--trials", "3", "--resume", str(root), *cheaper)
    monkeypatch.setenv("SANDBOX_IMAGE", "python:3.13-slim")
    with pytest.raises(ValueError, match="sandbox_image changed"):
        run(tmp_path, *LIVE, "--trials", "3", "--resume", str(root))
    monkeypatch.delenv("SANDBOX_IMAGE")
    monkeypatch.setenv("OPENAI_MODEL", "gpt-6.1-terra")
    with pytest.raises(ValueError, match="model, model_price changed"):
        run(tmp_path, *LIVE, "--trials", "3", "--resume", str(root))
    with pytest.raises(ValueError, match="no run.json"):
        run(tmp_path, "--resume", str(tmp_path / "missing"))


def test_one_cap_covers_every_trial_and_every_resume(tmp_path, live):
    # 250k input tokens cost $0.025 here, so a $0.11 cap is crossed by the fifth wake.
    live.tokens_per_wake = 250_000
    capped = (*LIVE[:-1], "0.11", "--trials", "1")
    assert run(tmp_path, *capped) == 1
    root = only_run(tmp_path)
    assert len(live.jobs) == 5
    assert json.loads((root / "spend.json").read_text())["spent_usd"] == pytest.approx(0.125)
    summary = json.loads((root / "summary.json").read_text())
    # The trial the cap cut off is left out instead of being scored as a zero.
    assert summary["finished_trials"] == 1
    assert summary["arms"][0]["reward"]["count"] == 1
    # A new command does not get a new budget.
    assert run(tmp_path, *capped, "--resume", str(root)) == 1
    assert len(live.jobs) == 5
    # A larger approved cap reruns the cut-off trial and finishes the plan.
    assert run(tmp_path, *LIVE, "--trials", "1", "--resume", str(root)) == 0
    summary = json.loads((root / "summary.json").read_text())
    assert summary["finished_trials"] == 3 and len(live.jobs) == 14
    assert json.loads((root / "spend.json").read_text())["spent_usd"] == pytest.approx(0.35)


def test_wakes_from_earlier_commands_count_against_the_allowance(tmp_path, live):
    assert run(tmp_path, *LIVE, "--trials", "1") == 0  # 1 + 5 + 4 wakes
    root = only_run(tmp_path)
    # A trial killed inside its second wake: one saved, one in flight.
    killed = root / Trial("quiet-week", "reactive", 1).path
    killed.mkdir(parents=True)
    (killed / "report.json").write_text('{"status": "running", "wakes": [{}]}')
    more = ("--actor", "sandbox", "--scenario", "quiet-week", "--max-cost-usd", "5")
    more += ("--trials", "2", "--resume", str(root))
    with pytest.raises(ValueError, match="--allow-live-wakes 22"):
        run(tmp_path, *more, "--allow-live-wakes", "21")
    assert run(tmp_path, *more, "--allow-live-wakes", "22") == 0
    assert len(live.jobs) == 20


def test_used_wakes_counts_a_wake_in_flight():
    assert used_wakes({"status": "running", "wakes": [{}, {}]}) == 3
    assert used_wakes({"status": "failed", "wakes": [{}, {}]}) == 2
    assert used_wakes(report("reactive", 0)) == 1


def test_a_trial_that_only_lost_its_last_memory_update_still_counts(tmp_path, live):
    # The first trial has one wake. Its only paid call crosses the cap, so memory is refused.
    live.tokens_per_wake = 250_000
    assert run(tmp_path, *LIVE[:-1], "0.02", "--trials", "1") == 1
    root = only_run(tmp_path)
    saved = json.loads((root / Trial("quiet-week", "reactive", 0).path / "report.json").read_text())
    assert saved["status"] == "completed" and saved["model_usage"]["refused_calls"] == 1
    summary = json.loads((root / "summary.json").read_text())
    assert summary["finished_trials"] == 1 and len(live.jobs) == 1
