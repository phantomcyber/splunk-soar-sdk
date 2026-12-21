import ssl
import time
import traceback
from unittest.mock import Mock
from urllib.parse import parse_qs

import httpx2
import pytest
from respx import MockResponse

from soar_sdk.auth.client import OAuthClientError
from soar_sdk.auth.factories import (
    create_oauth_auth,
    create_oauth_callback_handler,
    create_oauth_client,
)
from soar_sdk.auth.httpx_auth import OAuthBearerAuth
from soar_sdk.auth.models import OAuthGrantType


@pytest.fixture
def mock_auth_state():
    class MockAuthState:
        def __init__(self):
            self._data = {}

        def get_all(self, *, force_reload=False):
            return self._data

        def put_all(self, data):
            self._data = dict(data)

    return MockAuthState()


@pytest.fixture
def mock_asset(mock_auth_state):
    class MockAsset:
        def __init__(self):
            self.client_id = "test_client_id"
            self.client_secret = "test_client_secret"
            self.token_endpoint = "https://auth.example.com/token"
            self.auth_state = mock_auth_state

    return MockAsset()


class TestCreateOAuthAuth:
    def test_creates_oauth_auth_from_asset(self, mock_asset):
        auth = create_oauth_auth(mock_asset)
        assert isinstance(auth, OAuthBearerAuth)

    def test_uses_explicit_client_id(self, mock_asset):
        auth = create_oauth_auth(mock_asset, client_id="override_client_id")
        assert auth._oauth_client._config.client_id == "override_client_id"

    def test_uses_explicit_client_secret(self, mock_asset):
        auth = create_oauth_auth(mock_asset, client_secret="override_secret")
        assert auth._oauth_client._config.client_secret == "override_secret"

    def test_uses_explicit_token_endpoint(self, mock_asset):
        auth = create_oauth_auth(
            mock_asset, token_endpoint="https://custom.example.com/token"
        )
        assert (
            auth._oauth_client._config.token_endpoint
            == "https://custom.example.com/token"
        )

    def test_uses_explicit_scope(self, mock_asset):
        auth = create_oauth_auth(mock_asset, scope=["read", "write"])
        assert auth._oauth_client._config.scope == ["read", "write"]

    def test_auto_refresh_default_true(self, mock_asset):
        auth = create_oauth_auth(mock_asset)
        assert auth._auto_refresh is True

    def test_auto_refresh_can_be_disabled(self, mock_asset):
        auth = create_oauth_auth(mock_asset, auto_refresh=False)
        assert auth._auto_refresh is False

    def test_raises_when_no_client_id(self, mock_auth_state):
        class AssetWithoutClientId:
            auth_state = mock_auth_state
            token_endpoint = "https://auth.example.com/token"

        with pytest.raises(ValueError, match="client_id must be provided"):
            create_oauth_auth(AssetWithoutClientId())

    def test_raises_when_no_token_endpoint(self, mock_auth_state):
        class AssetWithoutTokenEndpoint:
            auth_state = mock_auth_state
            client_id = "test_client_id"

        with pytest.raises(ValueError, match="token_endpoint must be provided"):
            create_oauth_auth(AssetWithoutTokenEndpoint())

    def test_uses_token_url_fallback(self, mock_auth_state):
        class AssetWithTokenUrl:
            auth_state = mock_auth_state
            client_id = "test_client_id"
            client_secret = "test_secret"
            token_url = "https://auth.example.com/oauth/token"

        auth = create_oauth_auth(AssetWithTokenUrl())
        assert (
            auth._oauth_client._config.token_endpoint
            == "https://auth.example.com/oauth/token"
        )

    def test_infers_scope_from_string(self, mock_auth_state):
        class AssetWithStringScope:
            auth_state = mock_auth_state
            client_id = "test_client_id"
            client_secret = "test_secret"
            token_endpoint = "https://auth.example.com/token"
            scope = "read write admin"

        auth = create_oauth_auth(AssetWithStringScope())
        assert auth._oauth_client._config.scope == ["read", "write", "admin"]

    def test_infers_scope_from_list(self, mock_auth_state):
        class AssetWithListScope:
            def __init__(self):
                self.auth_state = mock_auth_state
                self.client_id = "test_client_id"
                self.client_secret = "test_secret"
                self.token_endpoint = "https://auth.example.com/token"
                self.scope = ["read", "write"]

        auth = create_oauth_auth(AssetWithListScope())
        assert auth._oauth_client._config.scope == ["read", "write"]

    def test_empty_string_scope_results_in_none(self, mock_auth_state):
        class AssetWithEmptyScope:
            auth_state = mock_auth_state
            client_id = "test_client_id"
            client_secret = "test_secret"
            token_endpoint = "https://auth.example.com/token"
            scope = ""

        auth = create_oauth_auth(AssetWithEmptyScope())
        assert auth._oauth_client._config.scope is None

    def test_explicit_scope_overrides_asset_scope(self, mock_auth_state):
        class AssetWithScope:
            auth_state = mock_auth_state
            client_id = "test_client_id"
            client_secret = "test_secret"
            token_endpoint = "https://auth.example.com/token"
            scope = "asset_scope"

        auth = create_oauth_auth(AssetWithScope(), scope=["explicit"])
        assert auth._oauth_client._config.scope == ["explicit"]


class TestCreateOAuthClient:
    def test_creates_httpx_client(self, mock_asset):
        with create_oauth_client(mock_asset) as client:
            assert isinstance(client, httpx2.Client)

    def test_client_has_oauth_auth(self, mock_asset):
        with create_oauth_client(mock_asset) as client:
            assert isinstance(client._auth, OAuthBearerAuth)

    def test_uses_default_timeout(self, mock_asset):
        with create_oauth_client(mock_asset) as client:
            assert client.timeout.connect == 30.0

    def test_uses_custom_timeout(self, mock_asset):
        with create_oauth_client(mock_asset, timeout=60.0) as client:
            assert client.timeout.connect == 60.0

    def test_passes_httpx_kwargs(self, mock_asset):
        with create_oauth_client(mock_asset, follow_redirects=True) as client:
            assert client.follow_redirects is True

    def test_passes_oauth_params_to_auth(self, mock_asset):
        with create_oauth_client(
            mock_asset, scope=["custom_scope"], auto_refresh=False
        ) as client:
            assert client._auth._oauth_client._config.scope == ["custom_scope"]
            assert client._auth._auto_refresh is False


class TestClientCredentialsClient:
    resource_url = "https://api.example.com/resource"

    @pytest.fixture
    def cached_token(self, mock_asset):
        def store(token=None, *, client_id=None):
            mock_asset.auth_state.put_all(
                {
                    "oauth": {
                        "client_id": client_id or mock_asset.client_id,
                        "token": {"access_token": "token-a", **(token or {})},
                    }
                }
            )

        return store

    @pytest.mark.parametrize("cache", ["missing", "expired", "different_client"])
    def test_acquires_token_before_first_request_with_renewal_disabled(
        self, httpx2_mock, mock_asset, cached_token, cache
    ):
        if cache == "expired":
            cached_token({"expires_at": time.time() - 60})
        elif cache == "different_client":
            cached_token(client_id="old-client")
        httpx2_mock.post(mock_asset.token_endpoint).respond(
            200, json={"access_token": "token-b"}
        )
        httpx2_mock.get(self.resource_url).respond(401)
        auth = create_oauth_auth(
            mock_asset, grant_type=OAuthGrantType.CLIENT_CREDENTIALS, auto_refresh=False
        )
        with httpx2.Client(auth=auth) as client:
            assert client.get(self.resource_url).status_code == 401

        token_call, resource_call = httpx2_mock.calls
        assert token_call.request.url == mock_asset.token_endpoint
        assert resource_call.request.url == self.resource_url
        assert resource_call.request.headers["Authorization"] == "Bearer token-b"
        assert (
            mock_asset.auth_state.get_all()["oauth"]["client_id"]
            == mock_asset.client_id
        )

    @pytest.mark.parametrize("replay_status", [200, 401])
    def test_replays_once_and_persists_replacement(
        self, httpx2_mock, mock_asset, cached_token, replay_status
    ):
        cached_token({"expires_at": time.time() + 3600})
        resource = httpx2_mock.post(url__startswith=self.resource_url)
        resource.mock(
            side_effect=[MockResponse(401), MockResponse(replay_status, text="replay")]
        )
        httpx2_mock.post(mock_asset.token_endpoint).respond(
            200, json={"access_token": "token-b"}
        )
        with create_oauth_client(
            mock_asset, grant_type=OAuthGrantType.CLIENT_CREDENTIALS
        ) as client:
            response = client.post(
                self.resource_url,
                params=[("tag", "one"), ("tag", "two")],
                json={"data": []},
                headers={"x-request-id": "request-id", "x-fixture": "present"},
            )

        assert response.status_code == replay_status
        assert response.text == "replay"
        first, renewal, replay = (call.request for call in httpx2_mock.calls)
        assert renewal.url == mock_asset.token_endpoint
        assert parse_qs(renewal.content.decode()) == {
            "grant_type": ["client_credentials"],
            "client_id": [mock_asset.client_id],
            "client_secret": [mock_asset.client_secret],
        }
        assert first.headers["Authorization"] == "Bearer token-a"
        assert replay.headers["Authorization"] == "Bearer token-b"
        assert first.url == replay.url == f"{self.resource_url}?tag=one&tag=two"
        assert first.method == replay.method == "POST"
        assert first.content == replay.content == b'{"data":[]}'
        assert (
            first.headers["x-request-id"]
            == replay.headers["x-request-id"]
            == "request-id"
        )
        assert first.headers["x-fixture"] == replay.headers["x-fixture"] == "present"
        assert (
            mock_asset.auth_state.get_all()["oauth"]["token"]["access_token"]
            == "token-b"
        )

        route = httpx2_mock.get(self.resource_url).respond(200)
        with create_oauth_client(
            mock_asset, grant_type=OAuthGrantType.CLIENT_CREDENTIALS
        ) as client:
            assert client.get(self.resource_url).status_code == 200
        assert route.calls.last.request.headers["Authorization"] == "Bearer token-b"
        assert len(httpx2_mock.calls) == 4

    @pytest.mark.parametrize(("status", "auto_refresh"), [(403, True), (401, False)])
    def test_returns_original_response_without_renewal(
        self, httpx2_mock, mock_asset, cached_token, status, auto_refresh
    ):
        cached_token()
        httpx2_mock.get(self.resource_url).respond(status)
        with create_oauth_client(
            mock_asset,
            grant_type=OAuthGrantType.CLIENT_CREDENTIALS,
            auto_refresh=auto_refresh,
        ) as client:
            assert client.get(self.resource_url).status_code == status
        assert len(httpx2_mock.calls) == 1

    def test_one_shot_body_is_sent_once(self, httpx2_mock, mock_asset, cached_token):
        cached_token()
        route = httpx2_mock.post(self.resource_url).respond(401, text="original")
        with create_oauth_client(
            mock_asset, grant_type=OAuthGrantType.CLIENT_CREDENTIALS, auto_refresh=True
        ) as client:
            response = client.post(
                self.resource_url, content=iter([b"part 1", b"part 2"])
            )
        assert response.status_code == 401
        assert response.text == "original"
        assert route.calls.last.request.content == b"part 1part 2"
        assert len(httpx2_mock.calls) == 1

    @pytest.mark.parametrize(
        "failure",
        [
            MockResponse(400, json={"error_description": "test_client_secret token-a"}),
            MockResponse(200, text="test_client_secret token-a"),
            MockResponse(200, json={"scope": "test_client_secret token-a"}),
            MockResponse(200, json={"access_token": ""}),
            httpx2.ConnectError("test_client_secret token-a"),
        ],
    )
    def test_failed_renewal_does_not_replay_or_expose_secrets(
        self, httpx2_mock, mock_asset, cached_token, failure
    ):
        cached_token()
        httpx2_mock.get(self.resource_url).respond(401)
        httpx2_mock.post(mock_asset.token_endpoint).mock(side_effect=[failure])
        with (
            create_oauth_client(
                mock_asset, grant_type=OAuthGrantType.CLIENT_CREDENTIALS
            ) as client,
            pytest.raises(OAuthClientError) as exc,
        ):
            client.get(self.resource_url)

        assert [str(call.request.url) for call in httpx2_mock.calls] == [
            self.resource_url,
            mock_asset.token_endpoint,
        ]
        assert (
            mock_asset.auth_state.get_all()["oauth"]["token"]["access_token"]
            == "token-a"
        )
        traceback_text = "".join(traceback.format_exception(exc.value))
        assert mock_asset.client_secret not in traceback_text
        assert "token-a" not in traceback_text

    @pytest.mark.parametrize("verify", [None, True, False, "context"])
    def test_tls_policy_reaches_both_clients(self, mock_asset, monkeypatch, verify):
        client_class = httpx2.Client
        verification_by_url = []
        token_url = "https://oauth.example.com/custom/token"

        def make_client(**kwargs):
            def respond(request):
                verification_by_url.append((str(request.url), kwargs["verify"]))
                if request.url == token_url:
                    return httpx2.Response(200, json={"access_token": "token-b"})
                return httpx2.Response(200)

            return client_class(transport=httpx2.MockTransport(respond), **kwargs)

        monkeypatch.setattr(httpx2, "Client", make_client)
        if verify == "context":
            verify = ssl.create_default_context()
        options = {} if verify is None else {"verify": verify}
        with create_oauth_client(
            mock_asset,
            grant_type=OAuthGrantType.CLIENT_CREDENTIALS,
            token_endpoint=token_url,
            **options,
        ) as client:
            assert client.get(self.resource_url).status_code == 200

        expected = True if verify is None else verify
        assert verification_by_url == [
            (token_url, expected),
            (self.resource_url, expected),
        ]

    def test_default_grant_still_uses_refresh_token(
        self, httpx2_mock, mock_asset, cached_token
    ):
        cached_token({"refresh_token": "refresh-a"})
        httpx2_mock.get(self.resource_url).mock(
            side_effect=[MockResponse(401), MockResponse(200)]
        )
        route = httpx2_mock.post(mock_asset.token_endpoint).respond(
            200, json={"access_token": "token-b"}
        )
        with create_oauth_client(mock_asset) as client:
            assert client.get(self.resource_url).status_code == 200
        form = parse_qs(route.calls.last.request.content.decode())
        assert form["grant_type"] == ["refresh_token"]
        assert form["refresh_token"] == ["refresh-a"]
        assert len(httpx2_mock.calls) == 3


class TestCreateOAuthCallbackHandler:
    def test_creates_callback_handler(self, mock_asset):
        def get_oauth_client(asset):
            from soar_sdk.auth.client import SOARAssetOAuthClient
            from soar_sdk.auth.models import OAuthConfig

            config = OAuthConfig(
                client_id=asset.client_id,
                client_secret=asset.client_secret,
                token_endpoint=asset.token_endpoint,
            )
            return SOARAssetOAuthClient(config, asset.auth_state)

        handler = create_oauth_callback_handler(get_oauth_client)
        assert callable(handler)

    def test_handler_returns_error_on_oauth_error(self, mock_asset):
        def get_oauth_client(asset):
            from soar_sdk.auth.client import SOARAssetOAuthClient
            from soar_sdk.auth.models import OAuthConfig

            config = OAuthConfig(
                client_id=asset.client_id,
                client_secret=asset.client_secret,
                token_endpoint=asset.token_endpoint,
            )
            return SOARAssetOAuthClient(config, asset.auth_state)

        handler = create_oauth_callback_handler(get_oauth_client)

        class MockRequest:
            def __init__(self):
                self.asset = mock_asset
                self.query = {
                    "error": ["access_denied"],
                    "error_description": ["User denied"],
                }

        response = handler(MockRequest())
        assert response.status_code == 400
        assert "Authorization failed" in response.content

    def test_handler_returns_error_on_missing_code(self, mock_asset):
        def get_oauth_client(asset):
            from soar_sdk.auth.client import SOARAssetOAuthClient
            from soar_sdk.auth.models import OAuthConfig

            config = OAuthConfig(
                client_id=asset.client_id,
                client_secret=asset.client_secret,
                token_endpoint=asset.token_endpoint,
            )
            return SOARAssetOAuthClient(config, asset.auth_state)

        handler = create_oauth_callback_handler(get_oauth_client)

        class MockRequest:
            def __init__(self):
                self.asset = mock_asset
                self.query = {}

        response = handler(MockRequest())
        assert response.status_code == 400
        assert "Missing authorization code" in response.content

    def test_handler_stores_auth_code_on_success(self, mock_asset):
        oauth_client = Mock()
        oauth_client.get_pending_session.return_value = Mock(state="expected_state")
        handler = create_oauth_callback_handler(lambda _asset: oauth_client)

        class MockRequest:
            def __init__(self):
                self.asset = mock_asset
                self.query = {
                    "code": ["auth_code_123"],
                    "state": ["expected_state"],
                }

        response = handler(MockRequest())
        assert response.status_code == 200
        assert "Authorization successful" in response.content
        oauth_client.set_authorization_code.assert_called_once_with("auth_code_123")

    @pytest.mark.parametrize(
        ("pending_session", "callback_state"),
        [
            (None, "expected_state"),
            (Mock(state=None), "expected_state"),
            (Mock(state="expected_state"), None),
            (Mock(state="expected_state"), "wrong_state"),
        ],
    )
    def test_handler_rejects_invalid_state(
        self, mock_asset, pending_session, callback_state
    ):
        oauth_client = Mock()
        oauth_client.get_pending_session.return_value = pending_session
        handler = create_oauth_callback_handler(lambda _asset: oauth_client)

        class MockRequest:
            def __init__(self):
                self.asset = mock_asset
                self.query = {"code": ["auth_code_123"]}
                if callback_state is not None:
                    self.query["state"] = [callback_state]

        response = handler(MockRequest())
        assert response.status_code == 400
        assert "Invalid OAuth state" in response.content
        oauth_client.set_authorization_code.assert_not_called()

    def test_handler_uses_custom_success_message(self, mock_asset):
        oauth_client = Mock()
        oauth_client.get_pending_session.return_value = Mock(state="expected_state")
        handler = create_oauth_callback_handler(
            lambda _asset: oauth_client, success_message="Custom success!"
        )

        class MockRequest:
            def __init__(self):
                self.asset = mock_asset
                self.query = {
                    "code": ["auth_code_123"],
                    "state": ["expected_state"],
                }

        response = handler(MockRequest())
        assert "Custom success!" in response.content
