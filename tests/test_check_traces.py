import importlib.util
import sys
from pathlib import Path

import pytest

FORMAL = Path(__file__).parents[1] / "formal" / "approval-flow"


@pytest.fixture
def check_traces(monkeypatch):
    monkeypatch.syspath_prepend(str(FORMAL))
    spec = importlib.util.spec_from_file_location("check_traces", FORMAL / "check_traces.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, "check_traces", module)
    spec.loader.exec_module(module)
    return module


def job(status, attempts, session, **changes):
    return {
        "job_id": "job",
        "status": status,
        "attempts": attempts,
        "session": session,
        "error": None,
        "saved_pause_id": None,
        "approvals": [],
        **changes,
    }


def names(check_traces, *changes):
    return [(step["step"], step.get("attempt")) for step in check_traces.name_steps(list(changes))]


def test_a_new_prompt_or_due_time_is_no_step(check_traces):
    queued = job("queued", 0, session=1)
    assert names(check_traces, queued, queued, job("running", 1, session=2)) == [("start", 1)]


def test_a_replaced_worker_keeps_its_own_attempt(check_traces):
    assert names(
        check_traces,
        job("queued", 0, session=1),
        job("running", 1, session=2),
        job("running", 2, session=3),
        job("completed", 2, session=2),
    ) == [("start", 1), ("start", 2), ("complete", 1)]


def test_the_session_tells_the_worker_from_the_evaluation_and_the_early_answer(check_traces):
    started = [job("queued", 0, session=1), job("running", 1, session=2)]
    assert names(
        check_traces,
        *started,
        job("completed", 1, session=9),
        job("completed", 1, session=2, error="OSError"),
    ) == [("start", 1), ("answer", 1), ("fail", 1)]
    assert names(check_traces, *started, job("failed", 1, session=9)) == [
        ("start", 1),
        ("stop", None),
    ]


@pytest.mark.parametrize("status", ["queued", "running", "waiting_approval"])
def test_a_finished_job_that_changes_again_has_no_name(check_traces, status):
    finished = [
        job("queued", 0, session=1),
        job("running", 1, session=2),
        job("completed", 1, session=2),
    ]
    assert names(check_traces, *finished, job(status, 1, session=9))[-1] == ("unknown", None)
