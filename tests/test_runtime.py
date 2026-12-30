import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from agents.run import _sandbox_memory_rollout_id
from agents.sandbox.capabilities import Memory
from agents.sandbox.memory.manager import _validate_rollout_id
from sqlalchemy.ext.asyncio import create_async_engine

from personal_agent import runtime
from personal_agent.config import Settings
from personal_agent.evaluation.sandbox_actor import ActionEnvelope


@pytest.mark.parametrize("structured", [False, True])
def test_runner_uses_file_safe_memory_id_and_configured_model(tmp_path, monkeypatch, structured):
    # Exercise our runtime wiring against the pinned SDK's grouping/validation rules.
    sandbox = MagicMock()
    sandbox.__aenter__ = AsyncMock(return_value=sandbox)
    sandbox.__aexit__ = AsyncMock(return_value=False)
    client = SimpleNamespace(create=AsyncMock(return_value=sandbox))
    monkeypatch.setenv("OPENAI_API_KEY", "test-placeholder")
    monkeypatch.setattr(runtime, "from_env", MagicMock())
    monkeypatch.setattr(runtime, "DockerSandboxClient", lambda docker: client)
    monkeypatch.setattr(runtime, "save_state", lambda path, state: None)
    paused_run = AsyncMock(return_value=None)
    monkeypatch.setattr(runtime, "paused_run", paused_run)
    observed = []

    async def run(agent, prompt, *, session, run_config, max_turns):
        rollout_id = _sandbox_memory_rollout_id(
            run_config=run_config, conversation_id=None, session=session
        )
        observed.append(_validate_rollout_id(rollout_id))
        memory = next(c for c in agent.capabilities if isinstance(c, Memory))
        assert memory.generate.phase_one_model == "configured-model"
        assert memory.generate.phase_two_model == "configured-model"
        assert memory.generate.phase_two_max_turns == 20
        # An ordinary job is told to check its result, and still gets the older instructions.
        assert agent.instructions == runtime.INSTRUCTIONS + runtime.CHECK_RESULT
        assert agent.output_type is (ActionEnvelope if structured else None)
        return SimpleNamespace(
            final_output=ActionEnvelope(actions=[]) if structured else "Done", interruptions=[]
        )

    monkeypatch.setattr(runtime.Runner, "run", run)

    async def scenario():
        url = "postgresql+asyncpg://unused:unused@localhost/unused"
        engine = create_async_engine(url)
        try:
            runner = runtime.SandboxRunner(
                Settings(url, tmp_path, "configured-model", "python:3.12-slim"),
                engine,
                output_type=ActionEnvelope if structured else None,
                # The evaluation CLIs run on a database without the queue tables.
                resumable=not structured,
            )
            result = await runner({"id": "test-job", "prompt": "Remember a preference"})
            assert (json.loads(result) if structured else result) == (
                {"actions": []} if structured else "Done"
            )
        finally:
            await engine.dispose()

    asyncio.run(scenario())
    assert observed == ["task-test-job"]
    # Only a worker's runner looks for a paused run; an evaluation runner never does.
    assert paused_run.await_count == (0 if structured else 1)


def test_an_evaluation_can_bring_a_model_a_turn_limit_and_no_workspace_tools(tmp_path, monkeypatch):
    sandbox = MagicMock()
    sandbox.__aenter__ = AsyncMock(return_value=sandbox)
    sandbox.__aexit__ = AsyncMock(return_value=False)
    client = SimpleNamespace(create=AsyncMock(return_value=sandbox))
    # The model object carries its own credentials, so no OpenAI key is needed.
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(runtime, "from_env", MagicMock())
    monkeypatch.setattr(runtime, "DockerSandboxClient", lambda docker: client)
    monkeypatch.setattr(runtime, "save_state", lambda path, state: None)
    model = MagicMock(spec=runtime.Model)

    async def run(agent, prompt, *, session, run_config, max_turns):
        assert agent.model is model and agent.capabilities == [] and max_turns == 200
        assert agent.instructions == runtime.INSTRUCTIONS
        return SimpleNamespace(final_output="Done", interruptions=[])

    monkeypatch.setattr(runtime.Runner, "run", run)

    async def scenario():
        url = "postgresql+asyncpg://unused:unused@localhost/unused"
        engine = create_async_engine(url)
        try:
            runner = runtime.SandboxRunner(
                Settings(url, tmp_path, "vendor/model", "unused"),
                engine,
                resumable=False,
                model=model,
                max_turns=200,
                workspace=False,
                check_result=False,
            )
            assert await runner({"id": "test-job", "prompt": "Sum the column"}) == "Done"
        finally:
            await engine.dispose()

    asyncio.run(scenario())
