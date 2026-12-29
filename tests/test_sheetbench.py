"""Both SheetBench arms against the local stand-in, with no model, key or HUD service."""

import asyncio
import json
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.hud

COSTS = ["--model-price", "1", "1", "1", "1"]


@pytest.fixture
def bench(tmp_path, monkeypatch):
    from personal_agent.evaluation.hud_adapter import configure_local_hud

    monkeypatch.setenv("HUD_API_KEY", "not-a-real-key")
    asyncio.run(configure_local_hud(tmp_path / "traces"))
    from personal_agent.evaluation import sheet_stand_in, sheetbench

    return SimpleNamespace(stand_in=sheet_stand_in, arms=sheetbench, directory=tmp_path)


def meter(limit=1.0):
    from personal_agent.metering import Budget, Price, UsageMeter

    return UsageMeter(Price(input=1, cached_input=1, cache_write=1, output=1), Budget(limit))


def run_task(bench, agent):
    from hud.runtime import LocalRuntime

    async def go():
        task = bench.stand_in.stand_in_task()
        job = await task.run(agent, runtime=LocalRuntime(task.environment))
        [trace] = job.traces
        return trace

    return asyncio.run(go())


def mote(bench, work):
    from hud.agents.types import AgentConfig

    return bench.arms.MoteAgent(AgentConfig(), work, bench.directory)


def test_mote_reaches_the_sheet_only_through_its_registry(bench):
    from personal_agent.runtime import mcp_tools

    seen = {}

    async def work(prompt, registry):
        seen["prompt"], seen["specs"] = prompt, registry.specs
        async with mcp_tools(registry) as remote:
            shot = await remote["browser__screenshot"].client.call_tool("screenshot", {})
            seen["image"] = shot.content[0].data
            write = remote["browser__write_answer"].client.call_tool
            await write("write_answer", {"cell": "A1", "value": "42"})
        return '{"score": 1}'

    trace = run_task(bench, mote(bench, work))
    # HUD's grader read the sheet: one of two cells is right, whatever the answer claims.
    assert (trace.reward, trace.status, trace.stop_reason) == (0.5, "completed", "done")
    assert seen["prompt"] == bench.stand_in.PROMPT
    assert {spec.name for spec in seen["specs"]} == {
        "browser__read_input",
        "browser__write_answer",
        "browser__screenshot",
    }
    # Any other effect would answer a repeated click from Mote's records.
    assert {spec.effect for spec in seen["specs"]} == {"none"}
    assert seen["image"] == bench.stand_in.SCREENSHOT_BASE64


def test_mote_is_still_graded_at_its_turn_limit_or_spending_cap(bench):
    from agents.exceptions import MaxTurnsExceeded

    from personal_agent.metering import SpendingCapReached

    def stops_with(error):
        async def work(prompt, registry):
            raise error

        return run_task(bench, mote(bench, work))

    limited = stops_with(MaxTurnsExceeded("200 turns"))
    assert (limited.status, limited.stop_reason, limited.reward) == ("completed", "max_steps", 0)
    capped = stops_with(SpendingCapReached("cap"))
    assert (capped.status, capped.error, capped.grade.is_error) == ("error", "cap", False)


class ScriptedChat:
    """The part of an OpenAI client that HUD's stock chat agent uses."""

    def __init__(self, turns):
        self.turns = iter(turns)
        self.requests = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **request):
        from openai.types.chat import ChatCompletion

        self.requests.append(json.loads(json.dumps(request)))
        calls = next(self.turns)
        message = {"role": "assistant", "content": None if calls else "Done"}
        if calls:
            message["tool_calls"] = [
                {
                    "id": f"call-{index}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
                for index, (name, arguments) in enumerate(calls)
            ]
        return ChatCompletion.model_validate(
            {
                "id": "scripted",
                "object": "chat.completion",
                "created": 1,
                "model": "scripted",
                "choices": [{"index": 0, "message": message, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 90, "completion_tokens": 10, "total_tokens": 100},
            }
        )


def stock(bench, client, usage, max_steps=9):
    from hud.agents.types import OpenAIChatConfig

    config = OpenAIChatConfig(model="scripted", model_client=client, max_steps=max_steps)
    return bench.arms.StockAgent(config, usage)


def test_the_stock_arm_is_hud_loop_with_metered_calls(bench):
    client = ScriptedChat(
        [
            [("screenshot", {})],
            [("write_answer", {"cell": f"A{row}", "value": v}) for row, v in ((1, "42"), (2, "2"))],
            [],
        ]
    )
    usage = meter()
    trace = run_task(bench, stock(bench, client, usage))
    assert (trace.reward, trace.stop_reason) == (1, "done")
    offered = {tool["function"]["name"] for tool in client.requests[0]["extra_body"]["tools"]}
    assert offered == {"read_input", "write_answer", "screenshot"}
    totals = usage.summary()
    assert (totals["model_calls"], totals["total_tokens"]) == (3, 300)


class ScriptedResponses:
    """The part of an OpenAI client that HUD's stock agent for OpenAI models uses."""

    def __init__(self, turns):
        self.turns = iter(turns)
        self.requests = []
        self.responses = self

    async def create(self, **request):
        from openai.types.responses import Response

        self.requests.append(request)
        calls = next(self.turns)
        text = {"type": "output_text", "text": "Done", "annotations": []}
        done = {"type": "message", "id": "m", "role": "assistant", "status": "completed"}
        output = [
            {
                "type": "function_call",
                "call_id": f"call-{index}",
                "name": name,
                "arguments": json.dumps(arguments),
            }
            for index, (name, arguments) in enumerate(calls)
        ] or [{**done, "content": [text]}]
        return Response.model_validate(
            {
                "id": f"scripted-{len(self.requests)}",
                "object": "response",
                "created_at": 1,
                "model": "scripted",
                "output": output,
                "parallel_tool_calls": True,
                "tool_choice": "auto",
                "tools": [],
                "usage": {
                    "input_tokens": 90,
                    "input_tokens_details": {"cached_tokens": 40, "cache_write_tokens": 0},
                    "output_tokens": 10,
                    "output_tokens_details": {"reasoning_tokens": 0},
                    "total_tokens": 100,
                },
            }
        )


def test_the_stock_arm_for_openai_models_sees_the_sheet_and_is_metered(bench):
    from hud.agents.types import OpenAIConfig

    writes = [("write_answer", {"cell": f"A{row}", "value": v}) for row, v in ((1, "42"), (2, "2"))]
    client = ScriptedResponses([[("screenshot", {})], writes, []])
    usage = meter()
    config = OpenAIConfig(model="scripted", model_client=client, max_steps=9)
    trace = run_task(bench, bench.arms.StockResponsesAgent(config, usage))
    assert (trace.reward, trace.stop_reason) == (1, "done")
    offered = {tool["name"] for tool in client.requests[0]["tools"]}
    assert offered == {"read_input", "write_answer", "screenshot"}
    assert bench.stand_in.SCREENSHOT_BASE64 in json.dumps(client.requests[1]["input"])
    totals = usage.summary()
    assert (totals["model_calls"], totals["cached_input_tokens"]) == (3, 120)
    assert totals["total_tokens"] == 300


def test_the_cap_stops_the_stock_arm_before_its_next_call(bench):
    client = ScriptedChat([[("read_input", {})], []])
    usage = meter(limit=0.00005)
    trace = run_task(bench, stock(bench, client, usage))
    assert len(client.requests) == 1 and usage.summary()["refused_calls"] == 1
    assert trace.status == "error" and "cap" in trace.error


def test_tool_images_reach_a_chat_model_after_the_whole_run_of_results(bench):
    def result(call, *parts):
        return {"type": "function_call_output", "call_id": call, "output": list(parts)}

    text = {"type": "input_text", "text": "ok"}
    old, new = ({"type": "input_image", "image_url": f"data:{n}"} for n in ("old", "new"))
    plain = {"type": "function_call_output", "call_id": "b", "output": "plain"}
    question = {"role": "user", "content": "next"}
    items = bench.arms.images_as_user_messages([result("a", text, old, new), plain, question])
    assert items[:2] == [result("a", text), plain]
    assert items[2]["role"] == "user" and items[2]["content"][1] == new
    assert items[3:] == [question]


def test_the_cli_refuses_to_start_without_a_key_or_a_price(tmp_path, monkeypatch):
    from personal_agent.evaluation.sheetbench_cli import execute, parser

    monkeypatch.delenv("HUD_API_KEY", raising=False)
    with pytest.raises(ValueError, match="Set HUD_API_KEY"):
        asyncio.run(execute(parser().parse_args(["--task", "any", "--output-dir", str(tmp_path)])))
    monkeypatch.setenv("SHEETBENCH_KEY", "")
    base = ["--stand-in", "--api-key-env", "SHEETBENCH_KEY", "--output-dir", str(tmp_path)]
    with pytest.raises(ValueError, match="Set SHEETBENCH_KEY"):
        asyncio.run(execute(parser().parse_args([*base, *COSTS])))
    monkeypatch.setenv("SHEETBENCH_KEY", "x")
    with pytest.raises(ValueError, match="No built-in price"):
        asyncio.run(execute(parser().parse_args(base)))


def test_a_run_that_reaches_its_cap_starts_no_more_attempts(tmp_path, monkeypatch):
    import openai

    from personal_agent.evaluation.sheetbench_cli import execute, parser

    class Client(ScriptedChat):
        async def __aenter__(self):
            return self

        async def __aexit__(self, *error):
            return None

    monkeypatch.setenv("SHEETBENCH_KEY", "x")
    monkeypatch.setattr(openai, "AsyncOpenAI", lambda **_: Client([[]]))
    options = ["--stand-in", "--arm", "hud", "--attempts", "3", "--api-key-env", "SHEETBENCH_KEY"]
    caps = ["--max-cost-usd", "0.00005", "--output-dir", str(tmp_path)]
    assert asyncio.run(execute(parser().parse_args([*options, *COSTS, *caps]))) == 1
    [path] = tmp_path.glob("*/report.json")
    report = json.loads(path.read_text())
    assert (report["status"], len(report["attempts"])) == ("stopped_at_cap", 1)
    assert report["arms"]["hud"]["scored"] == 1
