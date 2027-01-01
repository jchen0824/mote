"""Declarative tool registry. Config is data; the host still binds identity and authority."""

import re
import tomllib
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

if TYPE_CHECKING:
    from mcp.client.oauth import OAuthStore

Effect = Literal["none", "local", "external"]
Approval = Literal["never", "always"]
Grant = Literal["none", "goal", "global"]
Dedupe = Literal["revision", "arguments"]
Kind = Literal["builtin", "mcp_stdio", "mcp_http", "host_cli", "skills"]
Auth = Literal["token", "oauth"]
BuiltinName = Literal["read_goal", "save_brief", "notify"]

# OpenAI rejects dots in tool names, so resolved names stay within this pattern.
NAME_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
KINDS: tuple[str, ...] = ("builtin", "mcp_stdio", "mcp_http", "host_cli")
# Kinds a connector may use. Built-in tools and host commands stay in the MOTE_TOOLS file.
CONNECTOR_KINDS: tuple[str, ...] = ("mcp_stdio", "mcp_http")
# The only hosts a server may be reached on without TLS: nothing leaves this machine.
LOOPBACK_HOSTS = ("localhost", "127.0.0.1", "::1")


class ToolConfigError(ValueError):
    """Raised for any unusable tool configuration; the CLI reports it at startup."""


@dataclass(frozen=True)
class ToolSpec:
    name: str
    provider: str
    kind: Kind
    effect: Effect
    approval: Approval
    grant: Grant
    dedupe: Dedupe


# The built-in tools keep the policy they already have in control.py, which reads the
# grant and dedupe fields here when it authorizes and deduplicates a call.
BUILTIN_SPECS: dict[BuiltinName, ToolSpec] = {
    "read_goal": ToolSpec("read_goal", "builtin", "builtin", "none", "never", "none", "revision"),
    "save_brief": ToolSpec(
        "save_brief", "builtin", "builtin", "local", "never", "none", "revision"
    ),
    "notify": ToolSpec("notify", "builtin", "builtin", "local", "never", "goal", "revision"),
}

# Saves a skill the agent wrote as a draft. The runner offers it to a job that holds a grant for
# it; no configuration names it, and it has no override.
PROPOSE_SKILL = ToolSpec("propose_skill", "skills", "skills", "local", "never", "goal", "arguments")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ToolOverride(Strict):
    effect: Effect | None = None
    approval: Approval | None = None
    grant: Grant | None = None
    dedupe: Dedupe | None = None


class BuiltinProvider(Strict):
    id: str
    kind: Literal["builtin"]
    tools: list[BuiltinName]


class McpProvider(Strict):
    id: str
    # An explicit allow list keeps a server from widening the agent's reach on its own.
    allow: list[str] = Field(min_length=1)
    default_effect: Effect = "none"
    tools: dict[str, ToolOverride] = {}

    @model_validator(mode="after")
    def overrides_are_allowed(self) -> "McpProvider":
        unknown = sorted(set(self.tools) - set(self.allow))
        if unknown:
            raise ValueError(f"overrides {unknown} are not in allow")
        return self


class McpStdioProvider(McpProvider):
    kind: Literal["mcp_stdio"]
    command: str
    args: list[str] = []
    env_from_host: list[str] = []


class McpHttpProvider(McpProvider):
    kind: Literal["mcp_http"]
    url: str
    # The host variable that holds the server's bearer token, never the token itself.
    token_from_host: str | None = None
    # "token": saved with `connector set-token`. "oauth": a sign-in with `connector login`.
    # Connectors only.
    auth: Auth | None = None

    @model_validator(mode="after")
    def one_credential(self) -> "McpHttpProvider":
        if self.auth is not None and self.token_from_host is not None:
            raise ValueError("use either auth or token_from_host, not both")
        return self

    @field_validator("url")
    @classmethod
    def url_is_safe_to_send_a_token_to(cls, url: str) -> str:
        # The messages leave the URL out, because a refused one may hold a password.
        parts = urlsplit(url)
        if not parts.hostname or parts.scheme not in ("https", "http"):
            raise ValueError("must be an https:// address")
        if parts.scheme == "http" and parts.hostname not in LOOPBACK_HOSTS:
            raise ValueError("must use https, except on this machine")
        if parts.username is not None or parts.password is not None:
            raise ValueError(
                "must not contain a user name or password; use auth or token_from_host"
            )
        return url


class HostCliProvider(Strict):
    id: str
    kind: Literal["host_cli"]
    argv: list[str] = Field(min_length=1)
    allow_args: list[str] = []
    timeout_s: float = Field(gt=0)
    max_output_bytes: int = Field(gt=0)
    env_from_host: list[str] = []
    effect: Effect = "none"
    approval: Approval | None = None
    grant: Grant | None = None
    dedupe: Dedupe | None = None


Provider = Annotated[
    BuiltinProvider | McpStdioProvider | McpHttpProvider | HostCliProvider,
    Field(discriminator="kind"),
]


class ToolConfig(Strict):
    provider: list[Provider] = []


@dataclass(frozen=True, kw_only=True)
class McpServer:
    """One MCP server and which of its tools the host may expose.

    Config data only: the host holds the connection, and `host_variables` names the
    variables a server needs, never their values. `pinned` holds
    the definition of each allowed tool as the operator last accepted it, and a tool
    whose definition differs is withheld. None, for a server in the MOTE_TOOLS file,
    pins nothing.
    """

    provider: str
    allow: tuple[str, ...]
    host_variables: tuple[str, ...] = ()
    pinned: Mapping[str, str] | None = None


@dataclass(frozen=True, kw_only=True)
class StdioServer(McpServer):
    """A server the host starts as a process, with `host_variables` in its environment."""

    command: str
    args: tuple[str, ...] = ()


@dataclass(frozen=True, kw_only=True)
class HttpServer(McpServer):
    """A remote server. Its bearer token is in its one host variable, or stored, or unset.

    Stored credentials are read for every request, so a change needs no restart: `token`
    looks up a pasted one, and `store` holds what a browser sign-in saved. `connectors.py`
    fills in the one `auth` asks for; the registry never holds a value.
    """

    url: str
    auth: Auth | None = None
    token: Callable[[], Awaitable[str]] | None = None
    store: "OAuthStore | None" = None


@dataclass(frozen=True)
class HostCommand:
    """How the host runs one allow-listed CLI, and which arguments it may be given.

    Config data only: the host starts the process, and `env_from_host` names the
    variables it passes, never their values. `allow_args` holds the compiled
    patterns, so an unusable one fails at startup rather than at call time.
    """

    provider: str
    argv: tuple[str, ...]
    allow_args: tuple[re.Pattern[str], ...]
    timeout_s: float
    max_output_bytes: int
    env_from_host: tuple[str, ...]


def denied_argument(command: HostCommand, arguments: Mapping[str, object]) -> str | None:
    """Check one call's arguments against the allow list. `None` means it may run.

    Every argument must match one `allow_args` pattern over its whole length, so a
    provider that lists no pattern accepts no argument at all. The call carries the
    arguments and nothing else, so a spare key cannot vary the idempotency key.
    """
    if set(arguments) != {"args"}:
        return "denied_invalid_arguments"
    args = arguments["args"]
    if not isinstance(args, list) or not all(isinstance(value, str) for value in args):
        return "denied_invalid_arguments"
    if any(not any(pattern.fullmatch(value) for pattern in command.allow_args) for value in args):
        return "denied_argument_not_allowed"
    return None


@dataclass(frozen=True)
class ToolRegistry:
    specs: tuple[ToolSpec, ...]
    servers: tuple[McpServer, ...] = ()
    commands: tuple[HostCommand, ...] = ()


NO_TOOLS = ToolRegistry(())
DEFAULT_TOOLS = ToolRegistry(tuple(BUILTIN_SPECS.values()))


def _fail(source: str, problem: str) -> NoReturn:
    raise ToolConfigError(f"{source}: {problem}")


def _provider_label(raw: Mapping[str, Any], index: int) -> str:
    providers = raw.get("provider")
    entry = providers[index] if isinstance(providers, list) and index < len(providers) else None
    name = entry.get("id") if isinstance(entry, dict) else None
    return f"provider {name!r}: " if isinstance(name, str) else f"provider #{index}: "


def _problem(error: Mapping[str, Any], raw: Mapping[str, Any]) -> str:
    location = list(error["loc"])
    label = ""
    if len(location) >= 2 and location[0] == "provider" and isinstance(location[1], int):
        label = _provider_label(raw, location[1])
        location = location[2:]
        if location and location[0] in KINDS:
            location = location[1:]
    if error["type"] == "union_tag_invalid":
        return f"{label}unknown kind {error.get('ctx', {}).get('tag')!r}"
    if error["type"] == "union_tag_not_found":
        return f"{label}missing kind"
    field = ".".join(str(part) for part in location)
    if error["type"] == "missing":
        return f"{label}missing {field}"
    return f"{label}{field}: {error['msg']}" if field else f"{label}{error['msg']}"


def _spec(
    source: str,
    name: str,
    provider: str,
    kind: Kind,
    effect: Effect,
    approval: Approval | None,
    grant: Grant | None,
    dedupe: Dedupe | None,
) -> ToolSpec:
    if not NAME_PATTERN.match(name):
        _fail(source, f"tool {name!r}: name must match {NAME_PATTERN.pattern}")
    if name in BUILTIN_SPECS or name == PROPOSE_SKILL.name:
        # Built-in checks and policies are keyed by name; a lookalike must not inherit them.
        _fail(source, f"tool {name!r}: name is reserved for a built-in tool")
    if effect == "external" and approval is None:
        _fail(source, f"external tool {name!r} needs an explicit approval")
    return ToolSpec(
        name=name,
        provider=provider,
        kind=kind,
        effect=effect,
        approval=approval or "never",
        grant=grant or ("none" if effect == "none" else "goal"),
        dedupe=dedupe or ("arguments" if effect == "external" else "revision"),
    )


def _command(source: str, provider: HostCliProvider) -> HostCommand:
    patterns = []
    for pattern in provider.allow_args:
        try:
            patterns.append(re.compile(pattern))
        except re.error as error:
            _fail(source, f"provider {provider.id!r}: allow_args {pattern!r} is no regex ({error})")
    return HostCommand(
        provider=provider.id,
        argv=tuple(provider.argv),
        allow_args=tuple(patterns),
        timeout_s=provider.timeout_s,
        max_output_bytes=provider.max_output_bytes,
        env_from_host=tuple(provider.env_from_host),
    )


def _resolve(source: str, config: ToolConfig) -> ToolRegistry:
    specs: list[ToolSpec] = []
    servers: list[McpServer] = []
    commands: list[HostCommand] = []
    providers: set[str] = set()
    for provider in config.provider:
        if provider.id in providers:
            _fail(source, f"provider {provider.id!r} is declared twice")
        providers.add(provider.id)
        if isinstance(provider, BuiltinProvider):
            for builtin in provider.tools:
                specs.append(replace(BUILTIN_SPECS[builtin], provider=provider.id))
        elif isinstance(provider, HostCliProvider):
            commands.append(_command(source, provider))
            specs.append(
                _spec(
                    source,
                    provider.id,
                    provider.id,
                    provider.kind,
                    provider.effect,
                    provider.approval,
                    provider.grant,
                    provider.dedupe,
                )
            )
        else:
            if isinstance(provider, McpStdioProvider):
                servers.append(
                    StdioServer(
                        provider=provider.id,
                        allow=tuple(provider.allow),
                        host_variables=tuple(provider.env_from_host),
                        command=provider.command,
                        args=tuple(provider.args),
                    )
                )
            else:
                token = provider.token_from_host
                servers.append(
                    HttpServer(
                        provider=provider.id,
                        allow=tuple(provider.allow),
                        host_variables=(token,) if token is not None else (),
                        url=provider.url,
                        auth=provider.auth,
                    )
                )
            for name in provider.allow:
                override = provider.tools.get(name, ToolOverride())
                specs.append(
                    _spec(
                        source,
                        f"{provider.id}__{name}",
                        provider.id,
                        provider.kind,
                        override.effect or provider.default_effect,
                        override.approval,
                        override.grant,
                        override.dedupe,
                    )
                )
    _reject_repeated_tools(source, specs)
    return ToolRegistry(tuple(specs), tuple(servers), tuple(commands))


def _reject_repeated_tools(source: str, specs: Iterable[ToolSpec]) -> None:
    names: set[str] = set()
    for spec in specs:
        if spec.name in names:
            _fail(source, f"tool {spec.name!r} is declared twice")
        names.add(spec.name)


def _parse(source: str, raw: Mapping[str, Any]) -> ToolConfig:
    try:
        return ToolConfig.model_validate(raw)
    except ValidationError as error:
        _fail(source, "; ".join(_problem(item, raw) for item in error.errors()))


def _read_toml(source: str, path: Path) -> dict[str, Any]:
    try:
        with path.open("rb") as handle:
            return tomllib.load(handle)
    except OSError as error:
        _fail(source, f"cannot read the tool config ({error.strerror or error})")
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as error:
        _fail(source, f"invalid TOML ({error})")


def load_registry(path: Path | None) -> ToolRegistry:
    """Read the registry from TOML. Without a config the agent keeps today's built-in tools."""
    if path is None:
        return DEFAULT_TOOLS
    source = f"MOTE_TOOLS {path}"
    registry = _resolve(source, _parse(source, _read_toml(source, path)))
    for server in registry.servers:
        if isinstance(server, HttpServer) and server.auth is not None:
            _fail(
                source,
                f"provider {server.provider!r}: only a connector can store credentials; "
                "use token_from_host here",
            )
    return registry


def connector_registry(config: Mapping[str, Any], source: str) -> ToolRegistry:
    """Resolve one connector: an MCP provider the operator manages by name.

    Its fields and rules are those of a `[[provider]]` entry, so a connector cannot
    declare anything a config file could not. Built-in tools and host commands stay in
    the file.
    """
    kind = config.get("kind")
    if kind in KINDS and kind not in CONNECTOR_KINDS:
        _fail(source, f"a connector cannot use kind {kind!r}; use {' or '.join(CONNECTOR_KINDS)}")
    return _resolve(source, _parse(source, {"provider": [dict(config)]}))


def read_connector(path: Path) -> dict[str, Any]:
    """Read one connector's settings from TOML and check them, without the defaults."""
    source = f"connector file {path}"
    config = _read_toml(source, path)
    connector_registry(config, source)
    return config


def merge_registries(registries: Iterable[ToolRegistry]) -> ToolRegistry:
    """Join registries, refusing a provider or tool name that two of them declare."""
    specs: list[ToolSpec] = []
    servers: list[McpServer] = []
    commands: list[HostCommand] = []
    providers: set[str] = set()
    for registry in registries:
        declared = {spec.provider for spec in registry.specs}
        if repeated := sorted(providers & declared):
            _fail("connectors", f"provider {repeated[0]!r} is declared twice")
        providers |= declared
        specs += registry.specs
        servers += registry.servers
        commands += registry.commands
    _reject_repeated_tools("connectors", specs)
    return ToolRegistry(tuple(specs), tuple(servers), tuple(commands))
