"""Harbor tasks with a stand-in for Docker; no dataset, image or model."""

import asyncio
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.hud


@pytest.fixture
def pool(tmp_path, monkeypatch):
    from personal_agent.evaluation.hud_adapter import configure_local_hud

    asyncio.run(configure_local_hud(tmp_path / "traces"))
    from personal_agent.evaluation import harbor, sheetbench

    for family, names in (("records", ("a", "b", "c")), ("coding", ("a", "b"))):
        for name in names:
            folder = tmp_path / family / name
            for part in ("environment", "tests", "solution"):
                (folder / part).mkdir(parents=True)
            (folder / "instruction.md").write_text(f"Do {family} {name}\n")
            (folder / "environment" / "Dockerfile").write_text(f"FROM {family}")
            (folder / "task.toml").write_text("[environment]\ncpus = 1\n")
            (folder / "tests" / "test.sh").write_text("secret test")
            (folder / "solution" / "solve.sh").write_text("secret solution")
    folders = [tmp_path / "records", tmp_path / "coding"]
    return SimpleNamespace(
        module=harbor, arms=sheetbench, folders=folders, loaded=harbor.load_pool(folders)
    )


def test_ids_name_the_benchmark_and_equal_environments_share_an_image(pool):
    rows = pool.loaded.rows
    assert list(rows) == ["records/a", "records/b", "records/c", "coding/a", "coding/b"]
    names = {pool.module.image_name(row) for row in rows.values()}
    assert len(names) == 2
    before = dict(pool.loaded.sha256)
    (rows["coding/a"].folder / "environment" / "Dockerfile").write_text("FROM other")
    assert pool.module.image_name(rows["coding/a"]) not in names
    after = pool.module.load_pool(pool.folders).sha256
    (rows["records/b"].folder / "task.toml").write_text('[environment]\ndocker_image = "x/y:1"')
    assert pool.module.image_name(rows["records/b"]) == "x/y:1"
    assert after["records"] == before["records"] and after["coding"] != before["coding"]


def test_a_folder_without_tasks_or_tests_is_refused(pool, tmp_path):
    with pytest.raises(ValueError, match="No Harbor tasks"):
        pool.module.load_pool([tmp_path / "traces"])
    (pool.folders[0] / "a" / "tests" / "test.sh").unlink()
    with pytest.raises(ValueError, match=r"without tests/test\.sh"):
        pool.module.load_pool(pool.folders)


def test_two_benchmarks_cannot_share_a_name(pool, tmp_path):
    # Their tasks differ, but a sample and the report's hash would mix them up.
    other = tmp_path / "elsewhere" / "records" / "z"
    (other / "tests").mkdir(parents=True)
    (other / "instruction.md").write_text("Do z")
    (other / "tests" / "test.sh").write_text("test")
    with pytest.raises(ValueError, match="same folder name"):
        pool.module.load_pool([*pool.folders, other.parent])


def attempt(pool, monkeypatch, tmp_path, reward):
    """Run one task with a fake Docker; `reward` is what the task's tests write."""
    from hud.agents.types import AgentConfig
    from hud.runtime import LocalRuntime

    from personal_agent.evaluation import spreadsheetbench
    from personal_agent.runtime import mcp_tools

    calls, seen = [], {}

    async def docker(*args, stdin=b"", seconds=120):
        calls.append(args)
        if args[-2:] == ("cat", pool.module.REWARD):
            if reward is None:
                raise RuntimeError("docker exec failed: no such file")
            return reward
        return b"image" if args[0] == "images" else b"printed"

    async def work(prompt, registry):
        seen["prompt"] = prompt
        async with mcp_tools(registry) as remote:
            assert list(remote) == ["harbor__run_command"]
            call = remote["harbor__run_command"].client.call_tool
            seen["answer"] = (await call("run_command", {"command": "ls"})).content[0].text
        seen["agent_calls"] = list(calls)
        return "Done"

    # Both modules run containers: the shared output helper lives with the spreadsheet tasks.
    monkeypatch.setattr(pool.module, "docker", docker)
    monkeypatch.setattr(spreadsheetbench, "docker", docker)
    task = pool.module.harbor_task(pool.loaded.rows["records/a"], tmp_path)
    agent = pool.arms.MoteAgent(AgentConfig(timeout_seconds=60), work, tmp_path)
    job = asyncio.run(task.run(agent, runtime=LocalRuntime(task.environment)))
    [trace] = job.traces
    return SimpleNamespace(trace=trace, calls=calls, **seen)


def test_the_agent_never_has_the_tests_or_the_solution(pool, monkeypatch, tmp_path):
    ran = attempt(pool, monkeypatch, tmp_path, b"1\n")
    assert ran.trace.reward == 1 and not ran.trace.grade.is_error
    assert ran.prompt.startswith("Do records a") and "secret" not in ran.prompt
    assert ran.answer == "printed"
    [run] = [call for call in ran.calls if call[0] == "run"]
    assert run[run.index("--network") + 1] == "none" and "--volume" not in run
    # Nothing is copied in while the agent works; its own files at those paths go first.
    assert not any(call[0] == "cp" for call in ran.agent_calls)
    later = ran.calls[len(ran.agent_calls) :]
    clear, copy = later[0], later[1]
    assert clear[2:] == ("rm", "-rf", "/tests", pool.module.REWARD)
    assert copy[0] == "cp" and copy[1].endswith("/records/a/tests/.")
    assert not any("solution" in str(call) for call in ran.calls)
    assert ran.calls[-1][:2] == ("rm", "--force")
    assert (tmp_path / "verifier.txt").read_text() == "printed"


def test_a_missing_reward_is_no_score_rather_than_zero(pool, monkeypatch, tmp_path):
    assert attempt(pool, monkeypatch, tmp_path, None).trace.grade.is_error


def test_a_sample_takes_the_same_number_from_each_benchmark(pool, monkeypatch):
    async def scorable(row):
        return row.id != "records/b"

    monkeypatch.setattr(pool.module, "scorable", scorable)
    chosen, skipped = asyncio.run(pool.module.sample(pool.loaded, 1, 0))
    assert sorted(row.family for row in chosen) == ["coding", "records"]
    chosen, skipped = asyncio.run(pool.module.sample(pool.loaded, 2, 0))
    assert {row.id for row in chosen} == {"records/a", "records/c", "coding/a", "coding/b"}
    assert set(skipped) <= {"records/b"}
    used = frozenset({"coding/a"})
    chosen, _ = asyncio.run(pool.module.sample(pool.loaded, 1, 0, used))
    assert "coding/b" in {row.id for row in chosen}
    with pytest.raises(ValueError, match="Only 1 tasks of coding"):
        asyncio.run(pool.module.sample(pool.loaded, 2, 0, used))


@pytest.mark.parametrize(
    ("untouched", "solved", "expected"), [(0, 1, True), (1, 1, False), (0, 0, False)]
)
def test_a_task_is_scorable_when_only_the_reference_solution_passes(
    pool, monkeypatch, untouched, solved, expected
):
    rewards = [untouched, solved]

    async def docker(*args, stdin=b"", seconds=120):
        if args[-2:] == ("cat", pool.module.REWARD):
            return str(rewards.pop(0)).encode()
        return b"image"

    monkeypatch.setattr(pool.module, "docker", docker)
    row = pool.loaded.rows["records/a"]
    assert asyncio.run(pool.module.scorable(row)) is expected


def test_the_cli_checks_which_options_go_together(tmp_path):
    from personal_agent.evaluation import sheetbench_cli

    for options, message in (
        (["--harbor", "x", "--stand-in"], "--harbor does not go with"),
        (["--sample", "2"], "--sample needs --spreadsheetbench or --harbor"),
    ):
        args = sheetbench_cli.parser().parse_args([*options, "--output-dir", str(tmp_path)])
        with pytest.raises(ValueError, match=message):
            asyncio.run(sheetbench_cli.execute(args))
