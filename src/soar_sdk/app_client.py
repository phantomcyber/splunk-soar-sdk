__lazy_modules__ = {
    "collections.abc",
    "dataclasses",
    "httpx2",
    "soar_sdk.abstract",
    "soar_sdk.apis.artifact",
    "soar_sdk.apis.container",
    "soar_sdk.apis.vault",
    "soar_sdk.compat",
    "soar_sdk.shims.phantom.install_info",
    "typing",
}

from collections.abc import AsyncIterable, Iterable, Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import httpx2

from soar_sdk.abstract import JSONType, SOARClient, SOARClientAuth, SummaryType
from soar_sdk.apis.artifact import Artifact
from soar_sdk.apis.container import Container
from soar_sdk.apis.vault import Vault
from soar_sdk.compat import remove_when_soar_newer_than
from soar_sdk.shims.phantom.install_info import (
    get_verify_ssl_setting,
    is_onprem_broker_install,
    is_onprem_broker_rpc_install,
)

if TYPE_CHECKING:
    pass


@dataclass
class BasicAuth:
    """Basic authentication credentials for the SOAR API."""

    username: str
    password: str


class _NativeLoopbackTransport(httpx2.BaseTransport):
    """Use the TLS exception only for the configured local SOAR port."""

    def __init__(self, port: int | None) -> None:
        self._port = port
        self._local = httpx2.HTTPTransport(verify=False)
        self._verified = httpx2.HTTPTransport(verify=True)

    def handle_request(self, request: httpx2.Request) -> httpx2.Response:
        transport = self._local if request.url.port == self._port else self._verified
        return transport.handle_request(request)

    def close(self) -> None:
        self._local.close()
        self._verified.close()


class AppClient(SOARClient[SummaryType]):
    """An adapter between apps built with the SDK, and the APIs exposed by the BaseConnector class.

    Enables apps to access SOAR platform features, without having to import the closed-source "phantom" library directly. In the future, it should be replaced by another class that uses the API to interact with SOAR, instead of BaseConnector.
    """

    def __init__(self) -> None:
        # Call the BaseConnectors init first
        super().__init__()

        self._client = self._create_client(self.get_soar_base_url())
        self.csrf_token: str = ""

        self._artifacts_api = Artifact(soar_client=self)
        self._containers_api = Container(soar_client=self)
        self._vault_api = Vault(soar_client=self)
        self.basic_auth: BasicAuth | None = None

        self._summary: SummaryType | None = None
        self._message: str = ""
        self.__container_id: int = 0
        self.__asset_id: str = ""
        self._connector_run_id: int | None = None
        self._action_name: str | None = None

        self._user_hash_key: str = ""
        self._broker_ph_auth_token: str = ""

    @property
    def client(self) -> httpx2.Client:
        """The HTTP client used for making requests to the SOAR API."""
        return self._client

    @property
    def artifact(self) -> Artifact:
        """The SOAR Artifacts API."""
        return self._artifacts_api

    @property
    def container(self) -> Container:
        """The SOAR Containers API."""
        return self._containers_api

    @property
    def vault(self) -> Vault:
        """The SOAR Vault API."""
        return self._vault_api

    def get_executing_container_id(self) -> int:
        """Return the current Container ID passed in the Connector Run Action JSON."""
        return self.__container_id

    def get_asset_id(self) -> str:
        """Return the current Asset ID passed in the Connector Run Action JSON."""
        return self.__asset_id

    def _set_action_context(
        self, connector_run_id: int | None, action_name: str | None
    ) -> None:
        self._connector_run_id = connector_run_id
        self._action_name = action_name

    def _get_connector_run_context(self) -> tuple[int, str | None] | None:
        if self._connector_run_id is None:
            return None
        return self._connector_run_id, self._action_name

    def update_client(
        self, soar_auth: SOARClientAuth, asset_id: str = "", container_id: int = 0
    ) -> None:
        """Update the SOAR client with the given authentication and asset ID."""
        self.authenticate_soar_client(soar_auth)
        self._containers_api.set_executing_asset(asset_id)
        self.__container_id = container_id
        self.__asset_id = asset_id

    def authenticate_soar_client(self, soar_auth: SOARClientAuth) -> None:
        """Authenticate the SOAR client with the given authentication credentials."""
        self._user_hash_key = soar_auth.user_hash_key
        self._broker_ph_auth_token = soar_auth.broker_ph_auth_token

        session_id = soar_auth.user_session_token
        self._client = self._create_client(soar_auth.base_url)

        if is_onprem_broker_install() and self._broker_ph_auth_token:
            return

        if session_id:
            remove_when_soar_newer_than(
                "8.6.0",
                "Remove automation-session CSRF bootstrapping when SOAR 8.7 is n-2 "
                "at the SOAR 8.9 release; SOAR 8.6.x still requires it.",
            )
            # Fetch the login form before attaching the session, avoiding a
            # redirect to the authenticated homepage just to obtain CSRF.
            self.__fetch_csrf_token()
            self._client.cookies.set("sessionid", session_id)
        else:
            if soar_auth.username:
                self.__fetch_csrf_token()
                self.__basic_auth = BasicAuth(soar_auth.username, soar_auth.password)
                session_id = self.get_session_id()

        if session_id:
            current_cookies = self._client.headers.get("Cookie", "")
            update_cookies = f"sessionid={session_id};{current_cookies}"
            self._client.headers.update({"Cookie": update_cookies})

    @staticmethod
    def _create_client(base_url: str) -> httpx2.Client:
        """Keep native loopback SOAR requests local without requiring an IP SAN."""
        verify = get_verify_ssl_setting()
        url = httpx2.URL(base_url)
        if (
            verify
            and url.scheme == "https"
            and url.host == "127.0.0.1"
            and not is_onprem_broker_install()
        ):
            return httpx2.Client(
                base_url=base_url,
                verify=True,
                mounts={"https://127.0.0.1": _NativeLoopbackTransport(url.port)},
            )
        return httpx2.Client(base_url=base_url, verify=verify)

    def __fetch_csrf_token(self) -> None:
        """Fetch CSRF from the login response without following redirects."""
        response = self._client.get("/login", follow_redirects=False)
        if response.is_error:
            response.raise_for_status()
        csrf_token = response.cookies.get("csrftoken")
        if not csrf_token:
            raise ValueError("SOAR /login response did not include a CSRF token")
        self.csrf_token = csrf_token
        self._client.cookies.update(response.cookies)
        self._client.headers.update({"X-CSRFToken": self.csrf_token})
        cookies = f"csrftoken={self.csrf_token}"
        self._client.headers.update({"Cookie": cookies})

    def get_session_id(self) -> str:
        """Get the session ID for the authenticated user."""
        self._client.post(
            "/login",
            data={
                "username": self.__basic_auth.username,
                "password": self.__basic_auth.password,
                "csrfmiddlewaretoken": self.csrf_token,
            },
            headers={"Referer": f"{self._client.base_url}/login"},
        )
        session_id = self._client.cookies.get("sessionid")
        return session_id or ""

    def _prepare_broker_request(
        self, endpoint: str, headers: dict[str, str] | None
    ) -> tuple[str, dict[str, str]]:
        """Prepare endpoint and headers for broker api_proxy routing.

        On automation broker, routes requests through /rest/broker/api_proxy/*
        and adds the required authentication headers.
        """
        headers = headers or {}

        if not is_onprem_broker_install() or not self._broker_ph_auth_token:
            return endpoint, headers

        # Ensure endpoint starts with /
        if not endpoint.startswith("/"):
            endpoint = f"/{endpoint}"

        # Route through broker api_proxy
        endpoint = f"/rest/broker/api_proxy{endpoint}"

        # RPC brokers use ephemeral Bearer tokens, WebSocket brokers use ph-auth-token
        if is_onprem_broker_rpc_install():
            headers["Authorization"] = f"Bearer {self._broker_ph_auth_token}"
        else:
            headers["ph-auth-token"] = self._broker_ph_auth_token
        headers["PsaasImpersonationToken"] = self._user_hash_key

        return endpoint, headers

    def get(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | httpx2.QueryParams | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | tuple[str, str] | None = None,
        follow_redirects: bool = False,
        extensions: Mapping[str, Any] | None = None,
    ) -> httpx2.Response:
        """Perform a GET request to the specific endpoint using the SOAR client."""
        endpoint, headers = self._prepare_broker_request(endpoint, headers)
        response = self._client.get(
            endpoint,
            params=params,
            headers=headers,
            cookies=cookies,
            timeout=timeout,
            auth=auth or httpx2.USE_CLIENT_DEFAULT,
            follow_redirects=follow_redirects,
            extensions=extensions,
        )
        response.raise_for_status()
        return response

    def post(
        self,
        endpoint: str,
        *,
        content: str | bytes | Iterable[bytes] | AsyncIterable[bytes] | None = None,
        data: Mapping[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        json: JSONType | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        auth: httpx2.Auth | tuple[str, str] | None = None,
        timeout: float | httpx2.Timeout | None = None,
        follow_redirects: bool = True,
        extensions: Mapping[str, Any] | None = None,
    ) -> httpx2.Response:
        """Perform a POST request to the specific endpoint using the SOAR client."""
        endpoint, headers = self._prepare_broker_request(endpoint, headers)
        headers.update({"Referer": f"{self._client.base_url}/{endpoint}"})
        response = self._client.post(
            endpoint,
            headers=headers,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            cookies=cookies,
            auth=auth or httpx2.USE_CLIENT_DEFAULT,
            timeout=timeout,
            follow_redirects=follow_redirects,
            extensions=extensions,
        )
        response.raise_for_status()
        return response

    def put(
        self,
        endpoint: str,
        *,
        content: str | bytes | Iterable[bytes] | AsyncIterable[bytes] | None = None,
        data: Mapping[str, Any] | None = None,
        files: dict[str, Any] | None = None,
        json: JSONType | None = None,
        params: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        auth: httpx2.Auth | tuple[str, str] | None = None,
        timeout: float | httpx2.Timeout | None = None,
        follow_redirects: bool = True,
        extensions: Mapping[str, Any] | None = None,
    ) -> httpx2.Response:
        """Perform a PUT request to the specific endpoint using the SOAR client."""
        endpoint, headers = self._prepare_broker_request(endpoint, headers)
        headers.update({"Referer": f"{self._client.base_url}/{endpoint}"})
        response = self._client.put(
            endpoint,
            headers=headers,
            content=content,
            data=data,
            files=files,
            json=json,
            params=params,
            cookies=cookies,
            auth=auth or httpx2.USE_CLIENT_DEFAULT,
            timeout=timeout,
            follow_redirects=follow_redirects,
            extensions=extensions,
        )
        response.raise_for_status()
        return response

    def delete(
        self,
        endpoint: str,
        *,
        params: dict[str, Any] | httpx2.QueryParams | None = None,
        headers: dict[str, str] | None = None,
        cookies: dict[str, str] | None = None,
        auth: httpx2.Auth | tuple[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        follow_redirects: bool = False,
        extensions: Mapping[str, Any] | None = None,
    ) -> httpx2.Response:
        """Perform a DELETE request to the specific endpoint using the SOAR client."""
        endpoint, headers = self._prepare_broker_request(endpoint, headers)
        headers.update({"Referer": f"{self._client.base_url}/{endpoint}"})
        response = self._client.delete(
            endpoint,
            params=params,
            headers=headers,
            cookies=cookies,
            auth=auth
            or httpx2.BasicAuth(self.__basic_auth.username, self.__basic_auth.password)
            if self.basic_auth
            else None,  # type: ignore[arg-type]
            timeout=timeout,
            follow_redirects=follow_redirects,
            extensions=extensions,
        )
        response.raise_for_status()
        return response

    def set_summary(self, summary: SummaryType) -> None:
        """Set the summary for the action result."""
        self._summary = summary

    def set_message(self, message: str) -> None:
        """Set the message for the action result."""
        self._message = message

    def get_summary(self) -> SummaryType | None:
        """Get the summary for the action result."""
        return self._summary

    def get_message(self) -> str:
        """Get the message for the action result."""
        return self._message
