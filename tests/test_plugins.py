"""Plugins: folders of skills the operator adds, enables, disables and removes."""

import asyncio
import json
import os
import sys
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime

import pytest
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from docker import from_env
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import cli, control, plugins, runtime
from personal_agent.config import Settings
from personal_agent.plugins import PluginError, read_plugin
from personal_agent.store import enqueue
from personal_agent.tools import BUILTIN_SPECS, DEFAULT_TOOLS, ToolRegistry
from personal_agent.worker import run_once


def write_skill(folder, name=None, description="Use when a trip needs a plan.", extra=""):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "SKILL.md").write_text(
        f"---\nname: {name or folder.name}\ndescription: {description}\n{extra}---\n# Steps\n"
    )
    return folder


def write_plugin(root, **manifest):
    (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (root / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "travel", **manifest}))
    return root


def remove_containers(workspace):
    with closing(from_env()) as docker:
        for container in docker.containers.list(
            all=True, filters={"label": f"personal-agent.workspace={workspace}"}
        ):
            container.remove(force=True)


def test_a_plugin_is_read_with_what_mote_does_not_use_named(tmp_path):
    root = write_plugin(tmp_path / "any-folder", version="1.2.0", hooks={}, skills=["./more"])
    trip = write_skill(root / "skills/plan-trip", extra="allowed-tools: Bash(curl:*)\n")
    (trip / "scripts").mkdir()
    (trip / "scripts/cost.py").write_bytes(b"print(1)\n")
    (trip / "__pycache__").mkdir()
    (trip / "__pycache__/cost.pyc").write_bytes(b"\0")
    write_skill(root / "more/pack", description=">\n  Use when\n  packing.")
    (root / ".mcp.json").write_text("{}")
    (root / "commands").mkdir()

    plugin = read_plugin(root)
    assert (plugin.name, plugin.version) == ("travel", "1.2.0")
    found = {skill.name: skill for skill in plugin.skills}
    assert sorted(found) == ["pack", "plan-trip"]
    assert sorted(found["plan-trip"].files) == ["SKILL.md", "scripts/cost.py"]
    assert found["plan-trip"].ignored_fields == ("allowed-tools",)
    # The description is one line of the agent's instructions.
    assert found["pack"].description == "Use when packing."
    assert plugin.not_loaded == (".mcp.json", "commands", "plugin.json: hooks")


def test_a_single_skill_folder_is_a_plugin_of_one_skill(tmp_path):
    folder = write_skill(tmp_path / "checkout", name="plan-trip")
    (folder / "notes.md").write_text("Notes")
    plugin = read_plugin(folder)
    assert (plugin.name, [skill.name for skill in plugin.skills]) == ("plan-trip", ["plan-trip"])
    assert sorted(plugin.skills[0].files) == ["SKILL.md", "notes.md"]
    assert plugin.not_loaded == ()


@pytest.mark.parametrize(
    ("content", "problem"),
    [
        ("# Steps\n", "must start with frontmatter"),
        ("---\nname: [\n---\n", "not valid YAML"),
        ("---\njust text\n---\n", "valid dictionary"),
        ("---\nname: trip\n---\n", "description: Field required"),
        ("---\nname: ../trip\ndescription: d\n---\n", "name: Value error, use at most 64"),
        ("---\nname: trip\ndescription: '  '\n---\n", "use 1 to 1024 characters, not 0"),
        (f"---\nname: trip\ndescription: {'d' * 1025}\n---\n", "not 1025"),
    ],
)
def test_an_unusable_skill_is_refused_with_its_reason(tmp_path, content, problem):
    (tmp_path / "SKILL.md").write_text(content)
    with pytest.raises(PluginError) as error:
        read_plugin(tmp_path)
    assert str(error.value).startswith(str(tmp_path / "SKILL.md"))
    assert problem in str(error.value)


def test_an_unusable_plugin_is_refused_with_its_reason(tmp_path, monkeypatch):
    with pytest.raises(PluginError, match="is not a folder"):
        read_plugin(tmp_path / "absent")
    root = write_plugin(tmp_path / "travel")
    with pytest.raises(PluginError, match="has no skills"):
        read_plugin(root)
    write_skill(root / "skills/one", name="same")
    write_skill(root / "skills/two", name="same")
    with pytest.raises(PluginError, match="already has a skill named 'same'"):
        read_plugin(root)
    write_plugin(root, name="../travel")
    with pytest.raises(PluginError, match="name: Value error"):
        read_plugin(root)
    (root / ".claude-plugin/plugin.json").write_text("{")
    with pytest.raises(PluginError, match="is not valid JSON"):
        read_plugin(root)
    monkeypatch.setattr(plugins, "MAX_BYTES", 10)
    with pytest.raises(PluginError, match="is larger than"):
        read_plugin(root / "skills/one")


def test_a_plugin_cannot_reach_files_outside_its_folder(tmp_path):
    secret = write_skill(tmp_path / "private")
    root = write_plugin(tmp_path / "travel")
    skill = write_skill(root / "skills/trip")
    (skill / "key").symlink_to(secret / "SKILL.md")
    with pytest.raises(PluginError, match="not a link"):
        read_plugin(root)
    (skill / "key").unlink()
    (root / "skills/linked").symlink_to(secret)
    with pytest.raises(PluginError, match="not a link"):
        read_plugin(root)
    (root / "skills/linked").unlink()
    for place in ("../private", str(secret)):
        write_plugin(root, skills=place)
        with pytest.raises(PluginError, match=r"`\.\.` path|not a folder of the plugin"):
            read_plugin(root)


@pytest.mark.integration
def test_the_operator_manages_a_plugin_from_the_command_line(
    database, tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")

    def command(*args):
        monkeypatch.setattr(sys, "argv", ["personal-agent", "plugin", *map(str, args)])
        cli.main()
        return json.loads(capsys.readouterr().out)

    root = write_plugin(tmp_path / "travel", version="1.0.0")
    write_skill(root / "skills/plan-trip")
    added = command("add", root)
    assert added["enabled"] is False
    assert [skill["skill"] for skill in added["skills"]] == ["travel:plan-trip"]
    with pytest.raises(SystemExit, match="'travel' already exists"):
        command("add", root)
    assert command("enable", "travel") == {
        "plugin": "travel",
        "enabled": True,
        "using": {"travel:plan-trip": 1},
    }
    [listed] = command("list")
    assert (listed["name"], listed["version"], listed["enabled"]) == ("travel", "1.0.0", True)
    assert [skill["skill"] for skill in listed["skills"]] == ["travel:plan-trip"]
    assert command("disable", "travel")["enabled"] is False
    assert command("remove", "travel") == {"plugin": "travel", "removed": True}
    assert command("list") == []
    with pytest.raises(SystemExit, match="Unknown plugin 'travel'"):
        command("enable", "travel")


@pytest.mark.integration
def test_a_file_name_cannot_redraw_what_show_printed(database, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("DATABASE_URL", database)
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    skill = write_skill(tmp_path / "plan-trip")
    (skill / "a\x1b[2J\n===== fake =====").write_text("hidden\n")
    asyncio.run(add_folder(database, skill))
    monkeypatch.setattr(sys, "argv", ["personal-agent", "plugin", "show", "plan-trip"])
    cli.main()
    shown = capsys.readouterr().out
    assert "===== plan-trip/a\\x1b[2J\\n===== fake ===== =====\n" in shown
    assert "\x1b" not in shown


async def add_folder(database, folder):
    engine = create_async_engine(database)
    try:
        await plugins.add(engine, read_plugin(folder))
    finally:
        await engine.dispose()


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
def test_jobs_load_the_skills_that_are_enabled_when_they_start(database, tmp_path, monkeypatch):
    """The real worker, SDK runner and sandbox; only the model is scripted."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    # The scripted model has no answers for the SDK's memory phases, which are not under test.
    monkeypatch.setattr(runtime, "Memory", lambda **_: runtime.Shell())
    root = write_plugin(tmp_path / "travel")
    skill = write_skill(root / "skills/plan-trip")
    (skill / "cost.py").write_text("print('cost', 6 * 7)\n")
    workspace = tmp_path / "workspace"
    # Each job's copies are in a folder of its own, named by the job.
    enter = f"cd {runtime.SKILLS_DIR}/*/travel/plan-trip"

    async def scenario():
        engine = create_async_engine(database)

        async def job(key, *calls):
            """Run one job whose model makes these calls; return its instructions and answers."""
            steps = [
                [function_call(name, arguments, call_id=f"{key}-{number}")]
                for number, (name, arguments) in enumerate(calls)
            ]
            model = ScriptedModel([*steps, ModelStep(output=[assistant_message("Done.")])])
            runner = runtime.SandboxRunner(
                Settings(database, workspace, "scripted", "python:3.12-slim"),
                engine,
                model=model,
                skills=plugins.SkillLibrary(engine),
            )
            job_id = await enqueue(engine, key, datetime.now(UTC), key)
            assert await run_once(engine, runner) == "completed"
            model.assert_complete()
            seen = [
                str(item["output"])
                for item in model.last_call.input
                if item.get("type") == "function_call_output"
            ]
            return model.last_call, seen, f"{runtime.SKILLS_DIR}/{job_id}/travel/plan-trip"

        def shell(command):
            return "exec_command", {"cmd": command}

        load = ("load_skill", {"skill_name": "travel:plan-trip"})
        try:
            await plugins.add(engine, read_plugin(root))
            call, *_ = await job("off")
            assert "plan-trip" not in call.system_instructions
            assert not {"load_skill", "find_skills"} & {tool.name for tool in call.tools}

            await plugins.set_enabled(engine, "travel", True)
            call, seen, copy = await job(
                "on",
                ("load_skill", {"skill_name": "invented"}),
                load,
                shell(f"{enter} && python cost.py && echo 'print(0)' > cost.py"),
                load,
                shell(f"{enter} && cat cost.py"),
            )
            assert (
                f"- travel:plan-trip: Use when a trip needs a plan. (file: {copy})"
                in call.system_instructions
            )
            assert "find_skills" not in {tool.name for tool in call.tools}
            assert "not_found" in seen[0]
            assert copy in seen[1]
            assert "cost 42" in seen[2]
            # Loading again undoes the agent's edit.
            assert "6 * 7" in seen[4]

            await plugins.set_enabled(engine, "travel", False)
            call, seen, _ = await job("off-again", shell(f"ls {runtime.SKILLS_DIR}"))
            assert "plan-trip" not in call.system_instructions
            assert "No such file" in seen[0]
        finally:
            await engine.dispose()

    try:
        asyncio.run(scenario())
    finally:
        remove_containers(workspace)


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
def test_a_paused_job_finds_its_skill_after_another_job_ran(database, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setattr(runtime, "Memory", lambda **_: runtime.Shell())
    root = write_plugin(tmp_path / "travel")
    skill = write_skill(root / "skills/plan-trip")
    (skill / "cost.py").write_text("print('cost', 6 * 7)\n")
    workspace = tmp_path / "workspace"
    save_brief = replace(BUILTIN_SPECS["save_brief"], approval="always")
    guarded = ToolRegistry(
        tuple(save_brief if spec.name == "save_brief" else spec for spec in DEFAULT_TOOLS.specs)
    )
    load = function_call("load_skill", {"skill_name": "travel:plan-trip"}, call_id="load")
    look = function_call(
        "exec_command", {"cmd": f"find {runtime.SKILLS_DIR} -name cost.py"}, call_id="look"
    )
    use = function_call(
        "exec_command",
        {"cmd": f"python $(find {runtime.SKILLS_DIR} -name cost.py)"},
        call_id="use",
    )
    brief = function_call(
        "save_brief", {"text": "Status\nPending.\nOwner\nNot specified."}, call_id="brief"
    )
    done = ModelStep(output=[assistant_message("Done.")])

    async def scenario():
        engine = create_async_engine(database)

        async def run(*steps):
            """Run the next job in a new worker; return its status and its tools' answers."""
            model = ScriptedModel(list(steps))
            runner = runtime.SandboxRunner(
                Settings(database, workspace, "scripted", "python:3.12-slim"),
                engine,
                tools=guarded,
                model=model,
                skills=plugins.SkillLibrary(engine),
            )
            status = await run_once(engine, runner)
            model.assert_complete()
            return status, {
                item["call_id"]: str(item["output"])
                for item in model.last_call.input
                if item.get("type") == "function_call_output"
            }

        try:
            await plugins.add(engine, read_plugin(root))
            await plugins.set_enabled(engine, "travel", True)
            goal = await control.create_goal(
                engine, "meeting-1", "Keep the brief current", ["Status", "Owner"]
            )
            event = control.EventInput(
                key="changed",
                source="calendar",
                resource_id="meeting-1",
                revision=1,
                starts_at=datetime(2030, 1, 2, 4, tzinfo=UTC),
            )
            await control.ingest(engine, goal, event)
            assert (await run([load], [brief]))[0] == "waiting_approval"

            # Two jobs start and finish while the first one waits. The second finds only the
            # waiting job's copy, not the one its predecessor loaded.
            await enqueue(engine, "Another task", datetime.now(UTC), "other")
            assert (await run([load], done))[0] == "completed"
            await enqueue(engine, "A third task", datetime.now(UTC), "third")
            status, seen = await run([look], done)
            assert (status, seen["look"].count("cost.py")) == ("completed", 1)

            # The operator switches versions while the job waits. It keeps the copy it loaded, and
            # loading again gives it the version now in use, all of it.
            better = {
                "name": "travel:plan-trip",
                "update": True,
                "description": "Use when planning a trip.",
                "instructions": "Run cost.py.",
                "files": [{"path": "cost.py", "content": "print('cost', 50 + 50)"}],
            }
            await plugins.propose(engine, "job", better)
            await plugins.use(engine, "travel:plan-trip", 2)
            [request] = await control.list_approvals(engine)
            await control.decide_approval(engine, request["id"], approve=False)
            again = function_call("load_skill", {"skill_name": "travel:plan-trip"}, call_id="again")
            use_again = function_call(
                "exec_command",
                {"cmd": f"python $(find {runtime.SKILLS_DIR} -name cost.py)"},
                call_id="use-again",
            )
            status, seen = await run([use], [again], [use_again], done)
            assert status == "completed"
            assert "cost 42" in seen["use"]
            assert "cost 100" in seen["use-again"]

            # With nothing paused, the next job starts with no copies at all.
            await enqueue(engine, "A last task", datetime.now(UTC), "last")
            assert "cost.py" not in (await run([look], done))[1]["look"]
        finally:
            await engine.dispose()

    try:
        asyncio.run(scenario())
    finally:
        remove_containers(workspace)


@pytest.mark.integration
@pytest.mark.skipif(
    os.getenv("RUN_SANDBOX_TESTS") != "1",
    reason="Set RUN_SANDBOX_TESTS=1 with Docker running and python:3.12-slim available",
)
def test_a_job_searches_when_there_are_too_many_skills_to_list(database, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setattr(runtime, "Memory", lambda **_: runtime.Shell())
    load = function_call("load_skill", {"skill_name": "office:plan-trip"}, call_id="load")
    many = write_plugin(tmp_path / "office", name="office")
    for number in range(12):
        write_skill(many / f"skills/report-{number}", description="Use for reports. " + "x" * 900)
    write_skill(many / "skills/plan-trip", description="Use when a journey needs a plan.")
    off = write_plugin(tmp_path / "off", name="off")
    write_skill(off / "skills/journey", description="Use for any journey.")
    workspace = tmp_path / "workspace"

    async def scenario():
        engine = create_async_engine(database)
        library = plugins.SkillLibrary(engine)
        try:
            await plugins.add(engine, read_plugin(many))
            await plugins.add(engine, read_plugin(off))
            await plugins.set_enabled(engine, "office", True)
            # Any word matches, in another form too, and a disabled plugin's skill never does.
            assert [skill.name for skill in await library.search("plan my journeys!")] == [
                "plan-trip"
            ]
            assert len(await library.search("a report")) == plugins.MAX_FOUND
            for nothing in ("", "the & | !", "\0", "zebra"):
                assert await library.search(nothing) == ()

            model = ScriptedModel(
                [
                    [function_call("find_skills", {"query": "a journey"}, call_id="find")],
                    [function_call("find_skills", {"query": "zebra"}, call_id="miss")],
                    [load],
                    ModelStep(output=[assistant_message("Done.")]),
                ]
            )
            runner = runtime.SandboxRunner(
                Settings(database, workspace, "scripted", "python:3.12-slim"),
                engine,
                model=model,
                skills=library,
            )
            await enqueue(engine, "Plan a journey", datetime.now(UTC), "search")
            assert await run_once(engine, runner) == "completed"
            assert "You have 13 skills" in model.last_call.system_instructions
            assert "office:" not in model.last_call.system_instructions
            seen = {
                item["call_id"]: str(item["output"])
                for item in model.last_call.input
                if item.get("type") == "function_call_output"
            }
            assert "office:plan-trip" in seen["find"] and "report" not in seen["find"]
            assert "No skill matched" in seen["miss"]
            assert "loaded" in seen["load"] and "/office/plan-trip" in seen["load"]
        finally:
            await engine.dispose()

    try:
        asyncio.run(scenario())
    finally:
        remove_containers(workspace)
