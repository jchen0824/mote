"""A sign-in service for the fake MCP server: everyone who opens the page is signed in.

A test steers it with files next to the journal: `declined` makes the person say no,
`expired` drops every access token once, and `ended` refuses to refresh.
`unregistered`, read at the start, wants every app registered by hand. It writes each
token it issues to `issued`, so a test can look for them where they must not be.
"""

import secrets
import time
from pathlib import Path

from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    OAuthAuthorizationServerProvider,
    RefreshToken,
    construct_redirect_uri,
)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken


class SignIn(OAuthAuthorizationServerProvider[AuthorizationCode, RefreshToken, AccessToken]):
    def __init__(self, directory: Path):
        self.directory = directory
        self.clients: dict[str, OAuthClientInformationFull] = {}
        self.codes: dict[str, AuthorizationCode] = {}
        self.access: dict[str, AccessToken] = {}
        self.refresh: dict[str, RefreshToken] = {}

    def told(self, name: str) -> bool:
        return (self.directory / name).exists()

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        assert client_info.client_id
        self.clients[client_info.client_id] = client_info

    async def authorize(
        self, client: OAuthClientInformationFull, params: AuthorizationParams
    ) -> str:
        landing = str(params.redirect_uri)
        if self.told("declined"):
            return construct_redirect_uri(landing, error="access_denied", state=params.state)
        assert client.client_id
        code = AuthorizationCode(
            code=secrets.token_urlsafe(32),
            scopes=params.scopes or [],
            expires_at=time.time() + 60,
            client_id=client.client_id,
            code_challenge=params.code_challenge,
            redirect_uri=params.redirect_uri,
            redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
            resource=params.resource,
        )
        self.codes[code.code] = code
        return construct_redirect_uri(landing, code=code.code, state=params.state)

    async def load_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: str
    ) -> AuthorizationCode | None:
        return self.codes.get(authorization_code)

    def issue(self, source: AuthorizationCode | RefreshToken) -> OAuthToken:
        access, refresh = (f"fake-{kind}-{secrets.token_hex(16)}" for kind in ("access", "refresh"))
        shared = {
            "client_id": source.client_id,
            "scopes": source.scopes,
            "resource": source.resource,
        }
        self.access[access] = AccessToken(token=access, **shared)
        self.refresh[refresh] = RefreshToken(token=refresh, **shared)
        with (self.directory / "issued").open("a") as handle:
            handle.write(f"{access}\n{refresh}\n")
        return OAuthToken(access_token=access, refresh_token=refresh, expires_in=3600)

    async def exchange_authorization_code(
        self, client: OAuthClientInformationFull, authorization_code: AuthorizationCode
    ) -> OAuthToken:
        return self.issue(self.codes.pop(authorization_code.code))

    async def load_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: str
    ) -> RefreshToken | None:
        return None if self.told("ended") else self.refresh.get(refresh_token)

    async def exchange_refresh_token(
        self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]
    ) -> OAuthToken:
        return self.issue(self.refresh.pop(refresh_token.token))

    async def load_access_token(self, token: str) -> AccessToken | None:
        if self.told("expired"):
            (self.directory / "expired").unlink()
            self.access.clear()
        return self.access.get(token)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        self.access.clear()
        self.refresh.clear()
        (self.directory / "revoked").touch()
