import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("live_check", ROOT / "scripts/live_check.py")
assert spec and spec.loader
live_check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(live_check)


@pytest.fixture
def clean_checkout(monkeypatch):
    """Pretend the checkout is committed, and refuse any other setup command."""

    def setup(*args):
        if args[:2] == ("git", "rev-parse"):
            return "abc123"
        if args[:2] == ("git", "status"):
            return ""
        raise AssertionError(f"unexpected setup command: {args}")

    monkeypatch.setattr(live_check, "setup", setup)


@pytest.mark.parametrize("value", [None, "", "  "])
def test_a_missing_key_is_not_run_and_never_a_pass(monkeypatch, capsys, clean_checkout, value):
    if value is None:
        monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    else:
        monkeypatch.setenv("OPENAI_API_KEY", value)
    assert live_check.main() == live_check.NOT_RUN != 0
    out = capsys.readouterr().out
    assert "Live model check: not run" in out
    assert "OPENAI_API_KEY is not set" in out
    assert "passed" not in out


def test_a_key_under_another_name_is_named_without_its_value():
    with pytest.raises(live_check.NotRun) as stop:
        live_check.require_key({"OPENAI_KEY": "secret-value"})
    assert "OPENAI_KEY" in str(stop.value)
    assert "secret-value" not in str(stop.value)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (HTTPError("https://example.test", 401, "Unauthorized", {}, None), "HTTP 401"),
        (URLError("blocked host"), "blocked host"),
        (TimeoutError(), "TimeoutError"),
    ],
)
def test_an_unusable_key_or_network_is_not_run(monkeypatch, capsys, clean_checkout, error, reason):
    def refuse(request, timeout):
        assert request.full_url.endswith("/models/gpt-6-luna")
        raise error

    monkeypatch.setenv("OPENAI_API_KEY", "secret-value")
    monkeypatch.delenv("OPENAI_MODEL", raising=False)
    monkeypatch.setattr(live_check.urllib.request, "urlopen", refuse)
    assert live_check.main() == live_check.NOT_RUN
    out = capsys.readouterr().out
    assert reason in out
    assert "secret-value" not in out


def test_uncommitted_changes_are_not_run(monkeypatch, capsys):
    monkeypatch.setattr(live_check, "setup", lambda *args: " M uv.lock")
    assert live_check.main() == live_check.NOT_RUN
    assert "uncommitted changes" in capsys.readouterr().out


def test_setup_commands_never_receive_the_key(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "secret-value")
    seen = live_check.setup(sys.executable, "-c", "import os; print(sorted(os.environ))")
    assert "PATH" in seen
    assert "OPENAI_API_KEY" not in seen


def test_a_failed_setup_command_is_not_run():
    with pytest.raises(live_check.NotRun, match="no space left"):
        live_check.setup(sys.executable, "-c", "raise SystemExit('no space left')")
    with pytest.raises(live_check.NotRun, match="not installed"):
        live_check.setup("mote-missing-command")


BOTH = {"persistent": {}, "reset": {}}


@pytest.mark.parametrize(
    ("exit_code", "reports", "transcript", "verdict"),
    [
        (0, BOTH, "", "passed"),
        (0, BOTH, "Custom tool failed: retry", "passed"),
        (1, BOTH, "", "failed"),
        (0, {"persistent": {}}, "", "failed"),
        (0, {}, "", "failed"),
        (0, BOTH, "Failed to enqueue sandbox memory: boom", "failed"),
    ],
)
def test_only_a_complete_clean_run_passes(exit_code, reports, transcript, verdict):
    assert live_check.VERDICTS[live_check.judge(exit_code, reports, transcript)] == verdict


def test_summary_reads_the_reports_the_memory_cli_writes(tmp_path):
    """The reference actor writes the same report shape as the paid run."""
    memory = tmp_path / "memory"
    subprocess.run(
        [
            *(sys.executable, "-c"),
            "from personal_agent.evaluation.memory_cli import main; main()",
            *("--output-dir", str(memory)),
        ],
        cwd=ROOT,
        check=True,
        capture_output=True,
    )
    (memory / "transcript.txt").write_text("exit=0\n")
    reports, transcript = live_check.read_evidence(tmp_path)
    assert transcript == "exit=0\n"
    expected = list(reports["persistent"]["expected"].values())
    persistent, reset, wanted = live_check.recall_lines(reports)
    assert "status `completed`" in persistent
    assert f"answers `{json.dumps(expected)}`" in persistent
    assert "answers `[[], []]`" in reset
    assert json.dumps(expected) in wanted
