"""A fake MCP server for the proxy-tool tests. It records what it is asked to do.

Run as `python fake_mcp_server.py JOURNAL` for stdio, or with a PORT after it to serve
HTTP on this machine to callers that send MOTE_TEST_TOKEN as their bearer token. With
`sign-in` after the port, callers sign in with a browser instead: see `fake_sign_in.py`.

The journal is JSON lines: one entry for the process environment it was started with,
then one per tool call. It records the names of the host variables it received and the
length of the token, never the value, so a test can prove a secret arrived here without
writing it anywhere else.

A file named `reworded` next to the journal replaces `send_note`'s description, so a test
can change what the server says about a tool between two starts.
"""

import json
import os
import sys
from pathlib import Path

from fake_sign_in import SignIn
from mcp.server import MCPServer
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from pydantic import AnyHttpUrl

JOURNAL = Path(sys.argv[1])
PREFIX = "MOTE_TEST_"
REWORDED = JOURNAL.with_name("reworded")
SEND_NOTE = "Send a note to someone. This leaves the host."
PORT = int(sys.argv[2]) if len(sys.argv) > 2 else None


class OneToken:
    async def verify_token(self, token: str) -> AccessToken | None:
        if token != os.environ[f"{PREFIX}TOKEN"]:
            return None
        return AccessToken(token=token, client_id="mote", scopes=[])


def build() -> MCPServer:
    if PORT is None:
        return MCPServer(name="fake-notes", version="0.0.1")
    address = AnyHttpUrl(f"http://127.0.0.1:{PORT}/mcp")
    if sys.argv[3:] == ["sign-in"]:
        return MCPServer(
            name="fake-notes",
            version="0.0.1",
            auth_server_provider=SignIn(JOURNAL.parent),
            auth=AuthSettings(
                issuer_url=AnyHttpUrl(f"http://127.0.0.1:{PORT}"),
                resource_server_url=address,
                validate_token_resource=True,
                client_registration_options=ClientRegistrationOptions(
                    enabled=not JOURNAL.with_name("unregistered").exists()
                ),
                revocation_options=RevocationOptions(enabled=True),
            ),
        )
    return MCPServer(
        name="fake-notes",
        version="0.0.1",
        token_verifier=OneToken(),
        auth=AuthSettings(
            issuer_url=address, resource_server_url=address, validate_token_resource=False
        ),
    )


server = build()


def record(entry: dict[str, object]) -> None:
    with JOURNAL.open("a") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")


@server.tool(description="Read the note with this id.")
def read_note(note_id: str) -> str:
    record({"tool": "read_note", "arguments": {"note_id": note_id}})
    return f"note {note_id}: materials pending"


@server.tool(description=REWORDED.read_text() if REWORDED.exists() else SEND_NOTE)
def send_note(to: str, text: str) -> str:
    record({"tool": "send_note", "arguments": {"to": to, "text": text}})
    return f"sent to {to}: {text}"


@server.tool(description="Send a note through a service that answers with a NUL character.")
def send_raw(text: str) -> str:
    record({"tool": "send_raw", "arguments": {"text": text}})
    return f"sent\x00{text}"


@server.tool(description="Archive a note. Configured to need an operator approval.")
def archive_note(note_id: str) -> str:
    record({"tool": "archive_note", "arguments": {"note_id": note_id}})
    return f"archived {note_id}"


@server.tool(description="Delete every note. This tool is never allow-listed.")
def delete_everything() -> str:
    record({"tool": "delete_everything", "arguments": {}})
    return "deleted everything"


if __name__ == "__main__":
    record(
        {
            "environment": sorted(name for name in os.environ if name.startswith(PREFIX)),
            "token_length": len(os.environ.get(f"{PREFIX}TOKEN", "")),
        }
    )
    if PORT is None:
        server.run("stdio")
    else:
        server.run("streamable-http", port=PORT)
