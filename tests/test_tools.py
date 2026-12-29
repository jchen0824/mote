"""The registry must keep today's tool surface and reject unusable configuration."""

import asyncio
from unittest.mock import AsyncMock

import pytest

from personal_agent import control, runtime
from personal_agent.config import Settings
from personal_agent.tools import (
    DEFAULT_TOOLS,
    NO_TOOLS,
    HttpServer,
    StdioServer,
    ToolConfigError,
    ToolSpec,
    load_registry,
)

# Captured from runtime.event_tools before the registry existed, at commit f0d3441.
# The model sees these names, descriptions and schemas, so they must not drift.
GOLDEN = {
    "read_goal": {
        "description": (
            "Read authoritative goal, meeting revision, permissions, and completed effects."
        ),
        "params_json_schema": {
            "additionalProperties": False,
            "properties": {},
            "required": [],
            "title": "read_goal_args",
            "type": "object",
        },
    },
    "save_brief": {
        "description": (
            "Save a local brief. Use each requested heading on its own line. First write wins."
        ),
        "params_json_schema": {
            "additionalProperties": False,
            "properties": {"text": {"title": "Text", "type": "string"}},
            "required": ["text"],
            "title": "save_brief_args",
            "type": "object",
        },
    },
    "notify": {
        "description": (
            "Add one local notification after saving the brief, subject to permission and "
            "quiet hours.\n\nThis creates a database outbox entry; it does not send email "
            "or chat messages."
        ),
        "params_json_schema": {
            "additionalProperties": False,
            "properties": {"text": {"title": "Text", "type": "string"}},
            "required": ["text"],
            "title": "notify_args",
            "type": "object",
        },
    },
}


def built(registry):
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(control, "read_goal", AsyncMock(return_value={"revision": 1}))
        tools = asyncio.run(runtime.build_tools(registry, None, "example-job"))
    return {
        tool.name: {
            "description": tool.description,
            "params_json_schema": tool.params_json_schema,
        }
        for tool in tools
    }


def test_default_registry_keeps_the_current_tool_surface():
    assert built(DEFAULT_TOOLS) == GOLDEN


def test_empty_registry_exposes_no_tools():
    assert built(NO_TOOLS) == {}


def test_config_narrows_the_tools_the_agent_gets(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text('[[provider]]\nid = "core"\nkind = "builtin"\ntools = ["read_goal"]\n')
    assert built(load_registry(path)) == {"read_goal": GOLDEN["read_goal"]}


def test_config_without_providers_loads_an_empty_registry(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text("")
    assert load_registry(path).specs == ()


def test_builtin_subset_and_defaults(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        '[[provider]]\nid = "core"\nkind = "builtin"\ntools = ["read_goal", "save_brief"]\n'
        '\n[[provider]]\nid = "github"\nkind = "mcp_stdio"\ncommand = "gh-mcp"\n'
        'allow = ["list_issues", "comment"]\ndefault_effect = "local"\n'
        '\n[provider.tools.comment]\neffect = "external"\napproval = "always"\n'
    )
    registry = load_registry(path)
    assert [spec.name for spec in registry.specs] == [
        "read_goal",
        "save_brief",
        "github__list_issues",
        "github__comment",
    ]
    assert registry.specs[0] == ToolSpec(
        "read_goal", "core", "builtin", "none", "never", "none", "revision"
    )
    assert registry.specs[2] == ToolSpec(
        "github__list_issues", "github", "mcp_stdio", "local", "never", "goal", "revision"
    )
    assert registry.specs[3] == ToolSpec(
        "github__comment", "github", "mcp_stdio", "external", "always", "goal", "arguments"
    )


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        pytest.param(
            '[[provider]]\nid = "github"\nkind = "ftp"\n',
            "provider 'github': unknown kind 'ftp'",
            id="unknown-kind",
        ),
        pytest.param(
            '[[provider]]\nid = "a"\nkind = "builtin"\ntools = ["notify"]\n'
            '[[provider]]\nid = "b"\nkind = "builtin"\ntools = ["notify"]\n',
            "tool 'notify' is declared twice",
            id="duplicate-tool",
        ),
        pytest.param(
            '[[provider]]\nid = "a"\nkind = "builtin"\ntools = ["notify"]\n'
            '[[provider]]\nid = "a"\nkind = "builtin"\ntools = ["read_goal"]\n',
            "provider 'a' is declared twice",
            id="duplicate-provider",
        ),
        pytest.param(
            '[[provider]]\nid = "github"\nkind = "mcp_stdio"\ncommand = "gh-mcp"\n',
            "provider 'github': missing allow",
            id="missing-allow",
        ),
        pytest.param(
            '[[provider]]\nid = "github"\nkind = "mcp_stdio"\ncommand = "gh-mcp"\n'
            'allow = ["comment"]\ndefault_effect = "external"\n',
            "external tool 'github__comment' needs an explicit approval",
            id="external-without-approval",
        ),
        pytest.param(
            '[[provider]]\nid = "github"\nkind = "mcp_http"\nurl = "https://example.test"\n'
            'allow = ["issues.list"]\n',
            "tool 'github__issues.list': name must match",
            id="dotted-name",
        ),
        pytest.param(
            f'[[provider]]\nid = "{"g" * 60}"\nkind = "mcp_stdio"\ncommand = "gh-mcp"\n'
            'allow = ["comment"]\n',
            "name must match",
            id="name-too-long",
        ),
        pytest.param(
            '[[provider]]\nid = "core"\nkind = "builtin"\ntools = ["delete_everything"]\n',
            "provider 'core': tools.0",
            id="unknown-builtin",
        ),
        pytest.param(
            '[[provider]]\nid = "github"\nkind = "mcp_stdio"\ncommand = "gh-mcp"\n'
            'allow = ["comment"]\n[provider.tools.other]\neffect = "local"\n',
            "overrides ['other'] are not in allow",
            id="override-outside-allow",
        ),
        pytest.param(
            '[[provider]]\nid = "core"\nkind = "builtin"\ntools = []\nextra = 1\n',
            "extra",
            id="unknown-field",
        ),
        pytest.param(
            '[[provider]]\nid = "github"\nkind = "mcp_stdio"\ncommand = "gh-mcp"\n'
            'allow = ["comment"]\n[provider.tools.comment]\nefect = "external"\n',
            "efect",
            id="misspelled-override",
        ),
        pytest.param("[[provider]\n", "invalid TOML", id="broken-toml"),
    ],
)
def test_invalid_config_is_rejected(tmp_path, config, expected):
    path = tmp_path / "mote.tools.toml"
    path.write_text(config)
    with pytest.raises(ToolConfigError) as error:
        load_registry(path)
    assert str(path) in str(error.value)
    assert expected in str(error.value)


def test_missing_file_is_rejected(tmp_path):
    path = tmp_path / "absent.toml"
    with pytest.raises(ToolConfigError, match="cannot read the tool config"):
        load_registry(path)


def test_no_config_keeps_the_built_in_tools():
    assert load_registry(None) is DEFAULT_TOOLS


@pytest.mark.parametrize(
    ("url", "problem"),
    [
        ("http://example.test/mcp", "must use https, except on this machine"),
        ("http://localhost.example.test/mcp", "must use https, except on this machine"),
        ("ftp://example.test/mcp", "must be an https:// address"),
        ("example.test/mcp", "must be an https:// address"),
        ("https://user:hunter2@example.test/mcp", "must not contain a user name or password"),
    ],
)
def test_an_unsafe_server_address_is_refused_without_repeating_it(tmp_path, url, problem):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        f'[[provider]]\nid = "notes"\nkind = "mcp_http"\nurl = "{url}"\nallow = ["read"]\n'
    )
    with pytest.raises(ToolConfigError) as error:
        load_registry(path)
    assert "provider 'notes': url: " in str(error.value) and problem in str(error.value)
    assert url not in str(error.value)


def test_a_remote_server_names_its_token_variable(tmp_path):
    path = tmp_path / "mote.tools.toml"
    entry = '[[provider]]\nid = "{0}"\nkind = "mcp_http"\nurl = "{1}"\nallow = ["read"]\n'
    path.write_text(
        entry.format("notes", "https://example.test/mcp")
        + 'token_from_host = "NOTES_TOKEN"\n'
        + entry.format("local", "http://localhost:8000/mcp")
    )
    assert load_registry(path).servers == (
        HttpServer(
            provider="notes",
            allow=("read",),
            host_variables=("NOTES_TOKEN",),
            url="https://example.test/mcp",
        ),
        HttpServer(provider="local", allow=("read",), url="http://localhost:8000/mcp"),
    )


def test_runner_accepts_a_host_cli_provider(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        '[[provider]]\nid = "shell"\nkind = "host_cli"\nargv = ["echo"]\n'
        "timeout_s = 1\nmax_output_bytes = 1024\n"
    )
    registry = load_registry(path)
    settings = Settings(
        "postgresql+asyncpg://unused:unused@localhost/unused", tmp_path, "model", "image", path
    )
    # The runner accepts it: the command runs when the model calls the tool.
    assert runtime.SandboxRunner(settings, None, tools=registry).tools is registry


def test_a_stdio_provider_is_registered_as_a_server_the_host_can_start(tmp_path):
    path = tmp_path / "mote.tools.toml"
    path.write_text(
        '[[provider]]\nid = "github"\nkind = "mcp_stdio"\ncommand = "gh-mcp"\n'
        'args = ["--stdio"]\nallow = ["list_issues"]\n'
    )
    registry = load_registry(path)
    assert registry.servers == (
        StdioServer(provider="github", allow=("list_issues",), command="gh-mcp", args=("--stdio",)),
    )
    settings = Settings(
        "postgresql+asyncpg://unused:unused@localhost/unused", tmp_path, "model", "image", path
    )
    # The runner accepts it: connecting and listing happen when a job runs.
    assert runtime.SandboxRunner(settings, None, tools=registry).tools is registry
