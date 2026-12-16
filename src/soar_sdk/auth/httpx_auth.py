from __future__ import annotations

__lazy_modules__ = {
    "base64",
    "collections.abc",
    "httpx2",
    "soar_sdk.auth.client",
    "soar_sdk.auth.models",
}


import base64
from collections.abc import Generator

import httpx2

from soar_sdk.auth.client import ConfigurationChangedError, SOARAssetOAuthClient
from soar_sdk.auth.models import OAuthGrantType, OAuthToken


class BasicAuth(httpx2.Auth):
    """HTTPX2 authentication using HTTP Basic Authentication."""

    def __init__(self, username: str, password: str) -> None:
        self._username = username
        self._password = password

    def auth_flow(
        self,
        request: httpx2.Request,
    ) -> Generator[httpx2.Request, httpx2.Response]:
        """Add Basic authentication header to the request."""
        credentials = f"{self._username}:{self._password}"
        encoded = base64.b64encode(credentials.encode()).decode("ascii")
        request.headers["Authorization"] = f"Basic {encoded}"
        yield request


class StaticTokenAuth(httpx2.Auth):
    """HTTPX2 authentication using a static token."""

    def __init__(
        self,
        token: OAuthToken | str,
        *,
        token_type: str = "Bearer",  # noqa: S107
        header_name: str = "Authorization",
    ) -> None:
        if isinstance(token, str):
            self._access_token = token
        else:
            self._access_token = token.access_token
            token_type = token.token_type or token_type
        self._token_type = token_type
        self._header_name = header_name

    def auth_flow(
        self,
        request: httpx2.Request,
    ) -> Generator[httpx2.Request, httpx2.Response]:
        """Add authentication header to the request."""
        if self._token_type:
            request.headers[self._header_name] = (
                f"{self._token_type} {self._access_token}"
            )
        else:
            request.headers[self._header_name] = self._access_token
        yield request


class OAuthBearerAuth(httpx2.Auth):
    """HTTPX2 authentication using OAuth Bearer tokens."""

    requires_response_body = True

    def __init__(
        self,
        oauth_client: SOARAssetOAuthClient,
        *,
        auto_refresh: bool = True,
    ) -> None:
        self._oauth_client = oauth_client
        self._auto_refresh = auto_refresh
        self._token: OAuthToken | None = None

    def auth_flow(
        self,
        request: httpx2.Request,
    ) -> Generator[httpx2.Request, httpx2.Response]:
        """Handle authentication flow for a request."""
        if self._oauth_client.config.grant_type == OAuthGrantType.CLIENT_CREDENTIALS:
            yield from self._client_credentials_auth_flow(request)
            return

        if self._token is None or self._token.is_expired():
            self._token = self._oauth_client.get_valid_token(
                auto_refresh=self._auto_refresh
            )

        request.headers["Authorization"] = f"Bearer {self._token.access_token}"
        response = yield request

        if (
            response.status_code == 401
            and self._auto_refresh
            and self._token.refresh_token
        ):
            self._token = self._oauth_client.refresh_token(self._token.refresh_token)
            request.headers["Authorization"] = f"Bearer {self._token.access_token}"
            yield request

    def _client_credentials_auth_flow(
        self, request: httpx2.Request
    ) -> Generator[httpx2.Request, httpx2.Response]:
        try:
            token = self._oauth_client.get_stored_token()
        except ConfigurationChangedError:
            token = None
        if token is None or token.is_expired():
            token = self._oauth_client.fetch_token_with_client_credentials()

        # Inspect before sending so a transport reading a stream cannot make it
        # appear to have been buffered by the caller.
        try:
            body = request.content
        except httpx2.RequestNotRead:
            body = None

        request.headers["Authorization"] = f"Bearer {token.access_token}"
        response = yield request
        if response.status_code == 401 and self._auto_refresh and body is not None:
            token = self._oauth_client.fetch_token_with_client_credentials()
            replay = httpx2.Request(
                request.method,
                request.url,
                headers=request.headers,
                content=body,
                extensions=request.extensions,
            )
            replay.headers["Authorization"] = f"Bearer {token.access_token}"
            yield replay
