"""Usage, estimated cost and the spending cap, without a live model call."""

import asyncio
import json
from contextlib import suppress
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents import Usage
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient
from agents.testing import ModelStep, ScriptedModel, assistant_message
from agents.tracing import TracingProcessor, get_trace_provider, set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import runtime
from personal_agent.config import Settings
from personal_agent.evaluation import cli, spending
from personal_agent.evaluation.episode import run_episode
from personal_agent.evaluation.memory import memory_scenario, run_memory_trial
from personal_agent.evaluation.sandbox_actor import SandboxActor
from personal_agent.evaluation.world import World, scenario
from personal_agent.metering import (
    PRICES,
    Budget,
    Price,
    SpendingCapReached,
    Tokens,
    UsageMeter,
)

# One dollar per million tokens of any kind, so cost reads as tokens / 1M.
FLAT = Price(input=1, cached_input=1, cache_write=1, output=1)
EXTRACTED = json.dumps(
    {"rollout_slug": "week", "rollout_summary": "Prefers Status.", "raw_memory": "Prefers Status."}
)


def used(input_tokens, output_tokens):
    return Usage(
        requests=1,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=input_tokens + output_tokens,
    )


def says(text, usage):
    return ModelStep(output=[assistant_message(text)], usage=usage)


def test_cost_separates_cached_written_and_fresh_input():
    price = Price(input=10, cached_input=1, cache_write=12, output=50)
    tokens = Tokens(input=1000, cached_input=600, cache_write=100, output=200, reasoning=150)
    # 300 fresh + 600 cached + 100 written, and reasoning is already part of output.
    assert price.cost(tokens) == pytest.approx((3000 + 600 + 1200 + 10_000) / 1e6)


def test_long_context_reprices_the_whole_request_only_above_the_threshold():
    luna = PRICES["gpt-6-luna"]
    assert luna.cost(Tokens(input=272_000, output=1_000_000)) == pytest.approx(0.0272 + 0.5)
    assert luna.cost(Tokens(input=272_001, output=1_000_000)) == pytest.approx(0.0544002 + 0.75)


def test_the_cap_refuses_calls_once_reached_and_can_span_meters():
    budget = Budget(0.001)
    first, second = UsageMeter(FLAT, budget), UsageMeter(FLAT, budget)
    first.authorize("task")
    first.record("task", Tokens(input=999, output=0))
    second.authorize("task")
    second.record("task", Tokens(input=1, output=0))
    with pytest.raises(SpendingCapReached):
        first.authorize("memory_extraction")
    assert second.summary()["refused_calls"] == 0
    assert first.summary()["by_phase"]["memory_extraction"]["refused_calls"] == 1
    assert first.summary()["model_calls"] == 1 and first.summary()["cost_usd"] == 0.000999


def test_a_cap_without_a_price_is_rejected_and_an_unpriced_run_reports_unknown_cost():
    with pytest.raises(ValueError, match="needs a price"):
        UsageMeter(None, Budget(1))
    meter = UsageMeter(None, Budget(None))
    meter.record("task", Tokens(input=5, output=5))
    assert meter.summary()["cost_usd"] is None and meter.summary()["total_tokens"] == 10


@pytest.mark.parametrize("limit", [0, -1, float("nan"), float("inf")])
def test_invalid_caps_are_rejected(limit):
    with pytest.raises(ValueError):
        Budget(limit)
    with pytest.raises(SystemExit):
        cli.parser().parse_args(["--max-cost-usd", str(limit)])


def test_the_cli_needs_a_price_or_no_cap_for_an_unknown_model():
    def options(*args):
        return cli.parser().parse_args(args)

    assert options().max_cost_usd == spending.DEFAULT_MAX_COST_USD
    assert spending.model_price(options(), "gpt-6-luna") is PRICES["gpt-6-luna"]
    with pytest.raises(ValueError, match="No built-in price"):
        spending.model_price(options(), "unlisted")
    assert spending.model_price(options("--max-cost-usd", "none"), "unlisted") is None
    given = spending.model_price(options("--model-price", "1", "2", "3", "4"), "unlisted")
    assert isinstance(given, Price)
    assert (given.input, given.cached_input, given.cache_write, given.output) == (1, 2, 3, 4)


@pytest.fixture
def run_job(tmp_path, monkeypatch):
    """Run one job through the real runner and SDK memory phases, with a scripted model.

    A local-process sandbox stands in for Docker, so this needs neither Docker nor a key.
    """
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setattr(runtime, "from_env", MagicMock())
    monkeypatch.setattr(runtime, "SQLAlchemySession", lambda name, **_: None)

    class LocalClient:
        def __init__(self, docker):
            self.client = UnixLocalSandboxClient()

        async def create(self, *, manifest, snapshot, options):
            return await self.client.create(manifest=manifest, snapshot=snapshot, options=None)

    monkeypatch.setattr(runtime, "DockerSandboxClient", LocalClient)

    def run(steps, meter, on_answer=None):
        model = ScriptedModel(steps)
        model.model = "gpt-6-luna"
        provider = SimpleNamespace(get_model=lambda name: model)
        monkeypatch.setattr(runtime, "MultiProvider", lambda: provider)

        async def job():
            engine = create_async_engine("postgresql+asyncpg://unused:unused@localhost/unused")
            try:
                runner = runtime.SandboxRunner(
                    Settings("unused", tmp_path, "gpt-6-luna", "unused"),
                    engine,
                    resumable=False,
                    meter=meter,
                    on_answer=on_answer,
                )
                return await runner({"id": "metered", "prompt": "Remember I like Status"})
            finally:
                await engine.dispose()

        return model, lambda: asyncio.run(job())

    return run


def test_the_runner_meters_the_task_and_both_memory_phases(run_job):
    meter = UsageMeter(FLAT, Budget(1))
    model, job = run_job(
        [
            says("Done", used(100, 10)),
            says(EXTRACTED, used(200, 20)),
            says("Consolidated", used(300, 30)),
        ],
        meter,
    )
    assert job() == "Done"
    usage = meter.summary()
    assert {phase: part["total_tokens"] for phase, part in usage["by_phase"].items()} == {
        "task": 110,
        "memory_extraction": 220,
        "memory_consolidation": 330,
    }
    assert usage["total_tokens"] == 660 and usage["cost_usd"] == pytest.approx(0.00066)
    assert (usage["model_calls"], usage["refused_calls"], usage["calls_without_usage"]) == (3, 0, 0)
    # The metered task call keeps the defaults the SDK gives this model by name.
    assert model.first_call.model_settings.verbosity == "low"


def test_no_part_of_a_run_is_traced(run_job):
    started = []

    class Recorder(TracingProcessor):
        def on_trace_start(self, trace):
            started.append(trace.name)

        def on_trace_end(self, trace): ...
        def on_span_start(self, span): ...
        def on_span_end(self, span): ...
        def shutdown(self): ...
        def force_flush(self): ...

    previous = get_trace_provider()
    provider = DefaultTraceProvider()
    provider.set_disabled(False)
    provider.register_processor(Recorder())
    set_trace_provider(provider)
    try:
        steps = [says(text, used(1, 1)) for text in ("Done", EXTRACTED, "Consolidated")]
        model, job = run_job(steps, UsageMeter(FLAT, Budget(1)))
        assert job() == "Done"
    finally:
        set_trace_provider(previous)
    # The memory phases ran, and nothing was recorded for them or for the task.
    assert len(model.calls) == 3
    assert started == []


def test_the_answer_is_handed_over_before_memory_generation(run_job):
    seen = []

    async def on_answer(job, answer):
        seen.append((job["id"], answer, len(model.calls)))

    steps = [
        says("Done", used(1, 1)),
        says(EXTRACTED, used(1, 1)),
        says("Consolidated", used(1, 1)),
    ]
    model, job = run_job(steps, UsageMeter(FLAT, Budget(1)), on_answer)
    assert job() == "Done"
    # Only the task call had happened; both memory calls came after.
    assert seen == [("metered", "Done", 1)]
    assert len(model.calls) == 3


def test_the_cap_stops_memory_generation_but_keeps_the_answer(run_job):
    meter = UsageMeter(FLAT, Budget(0.0001))
    model, job = run_job([says("Done", used(100, 10)), says(EXTRACTED, used(200, 20))], meter)
    assert job() == "Done"
    assert len(model.calls) == 1
    assert meter.summary()["by_phase"]["memory_extraction"]["refused_calls"] >= 1


def test_a_failed_model_call_is_counted_without_usage(run_job):
    meter = UsageMeter(FLAT, Budget(1))
    _, job = run_job([RuntimeError("provider down")], meter)
    with pytest.raises(RuntimeError, match="provider down"):
        job()
    assert meter.summary()["by_phase"]["task"]["calls_without_usage"] == 1


def spending_runner(meter, answer):
    """Stand in for SandboxRunner: one 600-token task call per job, then its answer."""

    async def run(job):
        meter.authorize("task")
        meter.record("task", Tokens(input=600, output=0))
        return answer

    return run


def test_a_capped_episode_reports_usage_per_wake_and_stops():
    meter = UsageMeter(FLAT, Budget(0.001))
    actor = SandboxActor(spending_runner(meter, '{"actions": []}'))
    result = asyncio.run(run_episode(World(scenario()), actor, "event-driven", meter=meter))
    assert (result.status, result.error) == ("budget_exhausted", "spend_limit")
    assert result.metrics.reward == 0
    calls = [(w.model_usage["model_calls"], w.model_usage["refused_calls"]) for w in result.wakes]
    # The second call crosses the cap and finishes; the third never starts.
    assert calls == [(1, 0), (1, 0), (0, 1)]
    assert meter.summary()["total_tokens"] == 1200


def test_actions_count_when_the_cap_stops_only_the_memory_update():
    meter = UsageMeter(FLAT, Budget(0.0005))
    note = json.dumps({"actions": [{"kind": "notify", "key": "n", "text": "Hello"}]})
    task = spending_runner(meter, note)

    async def run(job):
        answer = await task(job)
        # The SDK catches this in its memory phase, so the runner still answers.
        with suppress(SpendingCapReached):
            meter.authorize("memory_extraction")
        return answer

    result = asyncio.run(
        run_episode(World(scenario()), SandboxActor(run), "event-driven", meter=meter)
    )
    first, second = result.wakes
    assert first.error is None and len(first.records) == 1
    assert first.model_usage["by_phase"]["memory_extraction"]["refused_calls"] == 1
    assert (second.error, second.records) == ("spend_limit", ())
    assert result.status == "budget_exhausted"


def test_a_capped_memory_trial_is_budget_exhausted():
    meter = UsageMeter(FLAT, Budget(0.0005))

    class Actor:
        async def recall(self, observation):
            await spending_runner(meter, "")(None)
            return ()

    result = asyncio.run(run_memory_trial(memory_scenario(), lambda _: Actor(), meter=meter))
    assert (result.status, result.error, len(result.wakes)) == (
        "budget_exhausted",
        "spend_limit",
        2,
    )


def test_the_episode_cli_reports_usage_and_gives_each_policy_its_own_cap(
    tmp_path, monkeypatch, capsys
):
    class Runner:
        def __init__(self, settings, engine, output_type, resumable, meter):
            self.run = spending_runner(meter, '{"actions": []}')

        async def __call__(self, job):
            return await self.run(job)

    monkeypatch.setattr(cli, "SandboxRunner", Runner)
    monkeypatch.setattr(cli, "create_async_engine", lambda url: AsyncMock())
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused/primary")
    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql+asyncpg://unused/evaluation")
    monkeypatch.setenv("OPENAI_MODEL", "fixture-model")
    options = ["--actor", "sandbox", "--output-dir", str(tmp_path), "--max-cost-usd", "0.002"]
    args = cli.parser().parse_args([*options, "--model-price", "1", "1", "1", "1"])
    assert asyncio.run(cli.execute(args)) == 1
    reports = {p.parent.name: json.loads(p.read_text()) for p in tmp_path.glob("*/*/report.json")}
    # Reactive has two wakes and fits; the others are cut off at the same cap.
    assert reports["reactive"]["status"] == "completed"
    assert reports["reactive"]["model_usage"]["total_tokens"] == 1200
    for policy in ("scheduled", "event-driven"):
        report = reports[policy]
        assert report["status"] == "budget_exhausted"
        assert report["result"]["error"] == "spend_limit"
        assert report["model_usage"]["total_tokens"] == 2400
        assert report["model_usage"]["cost_usd"] == pytest.approx(0.0024)
        assert report["limits"]["max_cost_usd"] == 0.002
        assert report["model_price"]["source"] == "operator"
        assert len(report["result"]["wakes"]) == 5
    assert "tokens=1200, cost=$0.0012" in capsys.readouterr().out


def test_an_unpriced_model_stops_the_cli_before_it_writes_anything(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://unused/primary")
    monkeypatch.setenv("EVAL_DATABASE_URL", "postgresql+asyncpg://unused/evaluation")
    monkeypatch.setenv("OPENAI_MODEL", "unlisted")
    args = cli.parser().parse_args(["--actor", "sandbox", "--output-dir", str(tmp_path)])
    with pytest.raises(ValueError, match="No built-in price"):
        asyncio.run(cli.execute(args))
    assert not list(tmp_path.iterdir())
