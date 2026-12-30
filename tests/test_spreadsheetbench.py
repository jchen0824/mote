"""Local SpreadsheetBench tasks with a stand-in for Docker; no dataset, scorer or model."""

import asyncio
import json
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.hud


@pytest.fixture
def bench(tmp_path, monkeypatch):
    from personal_agent.evaluation.hud_adapter import configure_local_hud

    asyncio.run(configure_local_hud(tmp_path / "traces"))
    from personal_agent.evaluation import sheetbench, spreadsheetbench

    data, scorer = tmp_path / "data", tmp_path / "scorer"
    scorer.mkdir()
    for name in spreadsheetbench.SCORER_FILES:
        (scorer / name).write_text("# the benchmark's own code")
    entries = []
    for name, start, answer in (
        ("7", "1_7_init.xlsx", "1_7_golden.xlsx"),
        ("8-1", "initial.xlsx", "golden.xlsx"),
        ("9", "1_9_init.xlsx", "1_8_golden.xlsx"),
    ):
        folder = data / "spreadsheet" / name
        folder.mkdir(parents=True)
        (folder / start).write_text(f"start {name}")
        (folder / answer).write_text(f"answer {name}")
        entries.append(
            {
                "id": int(name) if name.isdigit() else name,
                "instruction": f"Do {name}",
                "instruction_type": "Cell-Level Manipulation",
                "answer_position": "B2:B4",
            }
        )
    entries.append({**entries[0], "id": 10, "exclude": "broken"})
    (data / "dataset.json").write_text(json.dumps(entries))
    return SimpleNamespace(
        module=spreadsheetbench,
        arms=sheetbench,
        directory=tmp_path,
        data=data,
        scorer=scorer,
        loaded=spreadsheetbench.load_bench(data, scorer, "image"),
    )


def test_the_dataset_loads_without_excluded_tasks_whatever_its_files_are_called(bench):
    rows = bench.loaded.rows
    assert list(rows) == ["7", "8-1", "9"]
    assert [row.start.read_text() for row in rows.values()] == ["start 7", "start 8-1", "start 9"]
    assert [row.answer.name for row in rows.values()][1:] == ["golden.xlsx", "1_8_golden.xlsx"]
    assert set(bench.loaded.sha256) == {"dataset.json", "evaluation.py", "open_spreadsheet.py"}
    with pytest.raises(ValueError, match="file not found"):
        bench.module.load_bench(bench.data, bench.data, "image")


def attempt(bench, monkeypatch, saved, passed=True):
    """Run one task with a fake Docker; `saved` is what the agent leaves as its workbook."""
    from hud.agents.types import AgentConfig
    from hud.runtime import LocalRuntime

    from personal_agent.runtime import mcp_tools

    calls, seen = [], {}

    async def docker(*args, stdin=b"", seconds=120):
        calls.append((args, stdin))
        if "--detach" in args or args[0] == "rm" or stdin.startswith(b"start"):
            return b""
        if args[0] == "run":
            return json.dumps({"passed": passed, "recalculated": True}).encode()
        return b"x" * 20_000 if stdin else saved

    async def work(prompt, registry):
        seen["prompt"] = prompt
        async with mcp_tools(registry) as remote:
            assert list(remote) == ["spreadsheet__run_python"]
            call = remote["spreadsheet__run_python"].client.call_tool
            seen["shown"] = (await call("run_python", {"code": "print(1)"})).content[0].text
        return "done"

    monkeypatch.setattr(bench.module, "docker", docker)
    task = bench.module.spreadsheet_task(bench.loaded, bench.loaded.rows["7"], bench.directory)

    async def go():
        agent = bench.arms.MoteAgent(AgentConfig(), work, bench.directory)
        [trace] = (await task.run(agent, runtime=LocalRuntime(task.environment))).traces
        return trace

    return asyncio.run(go()), calls, seen


def test_the_agent_gets_one_tool_and_never_the_answer(bench, monkeypatch):
    trace, calls, seen = attempt(bench, monkeypatch, saved=b"workbook")
    assert (trace.reward, trace.status) == (1, "completed")
    assert "Do 7" in seen["prompt"] and "B2:B4" in seen["prompt"]
    assert len(seen["shown"]) < 11_000 and "output cut" in seen["shown"]
    assert (bench.directory / "output.xlsx").read_bytes() == b"workbook"
    [scoring] = [args for args, _ in calls if args[0] == "run" and "--detach" not in args]
    assert any(str(bench.loaded.rows["7"].answer) in part for part in scoring)
    others = repr([call for call in calls if call[0] != scoring])
    assert "golden" not in others and "answer 7" not in others and "scorer" not in others
    containers = [args for args, _ in calls if args[0] == "run"]
    assert len(containers) == 2
    assert all(args[args.index("--network") + 1] == "none" for args in containers)
    assert calls[-1][0][:2] == ("rm", "--force")


def test_a_wrong_or_missing_workbook_scores_zero(bench, monkeypatch):
    wrong, _, _ = attempt(bench, monkeypatch, saved=b"workbook", passed=False)
    assert (wrong.reward, wrong.grade.is_error) == (0, False)
    missing, calls, _ = attempt(bench, monkeypatch, saved=b"")
    assert (missing.reward, missing.grade.is_error) == (0, False)
    assert not [args for args, _ in calls if args[0] == "run" and "--detach" not in args]


def test_a_sample_passes_over_tasks_the_scorer_cannot_score_here(bench, monkeypatch):
    # Task 8-1 rejects its own answer, and task 9 accepts the untouched workbook.
    verdicts = {b"answer 7": True, b"start 9": True, b"answer 9": True}

    async def score(loaded, row, workbook):
        return verdicts.get(workbook, False)

    monkeypatch.setattr(bench.module, "score", score)
    seeds = [asyncio.run(bench.module.sample(bench.loaded, 1, seed)) for seed in range(5)]
    assert all([row.id for row in chosen] == ["7"] for chosen, _ in seeds)
    assert {task_id for _, skipped in seeds for task_id in skipped} == {"8-1", "9"}
    with pytest.raises(ValueError, match="Only 1 tasks"):
        asyncio.run(bench.module.sample(bench.loaded, 2, 0))


def test_a_sample_never_draws_a_task_of_an_earlier_report(bench, monkeypatch):
    from personal_agent.evaluation.sheetbench_cli import tasks_in

    async def score(loaded, row, workbook):
        return workbook.startswith(b"answer")

    monkeypatch.setattr(bench.module, "score", score)
    report = bench.directory / "report.json"
    report.write_text(json.dumps({"attempts": [{"task": "7"}, {"task": "9"}, {"task": "7"}]}))
    used = tasks_in([report])
    chosen, skipped = asyncio.run(bench.module.sample(bench.loaded, 1, 0, used))
    assert ([row.id for row in chosen], skipped) == (["8-1"], [])
    with pytest.raises(ValueError, match="Only 1 tasks"):
        asyncio.run(bench.module.sample(bench.loaded, 2, 0, used))


def test_the_cli_checks_which_options_go_together(tmp_path):
    from personal_agent.evaluation.sheetbench_cli import execute, parser

    folder = ["--spreadsheetbench", str(tmp_path)]
    for options, message in (
        (["--sample", "2"], "--sample needs --spreadsheetbench"),
        (["--sample", "2", *folder], "needs --scorer"),
        (["--stand-in", "--exclude", "report.json"], "--exclude needs --sample"),
        (["--stand-in", *folder, "--scorer", str(tmp_path)], "does not go with --stand-in"),
    ):
        with pytest.raises(ValueError, match=message):
            asyncio.run(execute(parser().parse_args(options)))
