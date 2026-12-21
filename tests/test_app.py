import ctypes
import io
import json
import os
from collections.abc import Generator, Iterator
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import pytest
from httpx2_respx import MockResponse

from soar_sdk.abstract import SOARClient, SOARClientAuth
from soar_sdk.action_results import ActionOutput, ActionResult
from soar_sdk.actions_manager import ActionsManager
from soar_sdk.app import App
from soar_sdk.asset import AssetField, BaseAsset
from soar_sdk.compat import PythonVersion
from soar_sdk.crypto import encrypt
from soar_sdk.input_spec import AppConfig, InputSpecification
from soar_sdk.models.container import Container
from soar_sdk.models.finding import Finding
from soar_sdk.params import OnESPollParams, OnPollParams, Params
from soar_sdk.shims.phantom.encryption_helper import encryption_helper
from soar_sdk.shims.phantom_common.app_interface.app_interface import SoarRestClient
from soar_sdk.webhooks.models import WebhookRequest, WebhookResponse

STATE_ENCRYPTION_APP_ID = "9b388c08-67de-4ca4-817f-26f8fb7cbf55"


@pytest.mark.parametrize(
    "kwargs, expected",
    [
        ({}, "3.13,3.15"),
        ({"python_version": [PythonVersion.PY_3_13]}, [PythonVersion.PY_3_13]),
        ({"python_version": [PythonVersion.PY_3_15]}, [PythonVersion.PY_3_15]),
        ({"python_version": PythonVersion.all()}, PythonVersion.all()),
        ({"python_version": "3.15"}, "3.15"),
    ],
)
def test_app_python_version_defaults_and_overrides(kwargs, expected):
    app = _make_state_encryption_app(**kwargs)
    assert app.app_meta_info["python_version"] == expected


@pytest.mark.parametrize("python_version", ["3.14", ["3.14"]])
def test_app_rejects_python314(python_version):
    with pytest.raises(ValueError, match="Unsupported Python version: 3.14"):
        _make_state_encryption_app(python_version=python_version)


def _make_state_encryption_app(**kwargs):
    return App(
        name="state_encryption_app",
        appid=STATE_ENCRYPTION_APP_ID,
        app_type="sandbox",
        logo="logo.svg",
        logo_dark="logo_dark.svg",
        product_vendor="Splunk",
        product_name="Example App",
        publisher="Splunk",
        **kwargs,
    )


def _write_state_partitions(
    app: App, input_spec: InputSpecification
) -> dict[str, object]:
    @app.action()
    def write_state(params: Params, asset: BaseAsset) -> ActionOutput:
        asset.auth_state["secret"] = "auth"
        asset.cache_state["visible"] = "cache"
        asset.ingest_state["visible"] = "ingest"
        return ActionOutput()

    input_spec.action = "write_state"
    input_spec.identifier = "write_state"

    app.handle(input_spec.model_dump_json())

    return app.actions_manager.load_state()


def _decrypt_state_partition(
    raw_state: dict[str, object], state_key: str, asset_id: str = "1"
) -> dict[str, object]:
    return json.loads(encryption_helper.decrypt(raw_state[state_key], asset_id))


def test_app_run(example_app):
    with mock.patch("soar_sdk.app_cli_runner.AppCliRunner.run") as run_mock:
        example_app.cli()

    assert run_mock.called


def test_handle(example_app: App, simple_action_input: InputSpecification):
    class TestAsset(BaseAsset):
        client_id: str
        client_secret: str = AssetField(sensitive=True)

    example_app.asset_cls = TestAsset

    simple_action_input.config = AppConfig(
        app_version="1.0.0",
        directory=".",
        main_module="example_connector.py",
        client_id="test_client_id",
        client_secret=encrypt("test_client_secret", simple_action_input.asset_id),
    )

    with mock.patch.object(example_app.actions_manager, "handle") as mock_handle:
        example_app.handle(simple_action_input.model_dump_json())

    mock_handle.assert_called_once()
    # Ensure that the encrypted asset configs get decrypted correctly
    assert example_app._raw_asset_config.get("client_id") == "test_client_id"
    assert example_app._raw_asset_config.get("client_secret") == "test_client_secret"


@pytest.mark.parametrize(
    ("connector_run_id", "action", "metadata", "expected_metadata"),
    [
        (
            789,
            "upload evidence",
            None,
            {"app_run_id": 789, "action": "upload evidence"},
        ),
        (
            789,
            "upload evidence",
            {"classification": "report", "action": "custom", "app_run_id": None},
            {"classification": "report", "action": "custom", "app_run_id": 789},
        ),
        (
            789,
            "upload evidence",
            {"app_run_id": "456", "action": "custom"},
            {"app_run_id": "456", "action": "custom"},
        ),
        (789, None, {}, {"app_run_id": 789}),
        (None, "upload evidence", None, None),
        (0, "upload evidence", {}, {}),
    ],
)
def test_vault_upload_metadata_uses_current_app_run(
    simple_app: App,
    simple_action_input: InputSpecification,
    monkeypatch,
    connector_run_id,
    action,
    metadata,
    expected_metadata,
):
    original_metadata = metadata.copy() if metadata is not None else None
    vault_backend = mock.Mock()
    monkeypatch.setattr(simple_app.soar_client.vault, "phantom_vault", vault_backend)

    @simple_app.action()
    def upload_evidence(params: Params, soar: SOARClient) -> ActionOutput:
        soar.vault.add_attachment(123, "/tmp/evidence.txt", "evidence.txt", metadata)
        soar.vault.create_attachment(123, b"evidence", "evidence.txt", metadata)
        return ActionOutput()

    raw = simple_action_input.model_dump(exclude={"connector_run_id"})
    raw.update(identifier="upload_evidence", action=action, action_run_id=123)
    if connector_run_id is not None:
        raw["connector_run_id"] = connector_run_id
    simple_app.handle(json.dumps(raw))

    vault_backend.add_attachment.assert_called_once_with(
        123, "/tmp/evidence.txt", "evidence.txt", expected_metadata
    )
    vault_backend.create_attachment.assert_called_once_with(
        123, b"evidence", "evidence.txt", expected_metadata
    )
    assert metadata == original_metadata

    simple_app.soar_client.vault.create_attachment(123, b"local", "local.txt")
    vault_backend.create_attachment.assert_called_with(123, b"local", "local.txt", None)


@pytest.mark.parametrize("identifier", ["on_poll", "on_es_poll", "test_connectivity"])
def test_vault_upload_ignores_poll_and_connectivity_run_ids(
    simple_app: App,
    simple_action_input: InputSpecification,
    monkeypatch: pytest.MonkeyPatch,
    identifier: str,
) -> None:
    vault_backend = mock.Mock()
    monkeypatch.setattr(simple_app.soar_client.vault, "phantom_vault", vault_backend)
    monkeypatch.setattr(simple_app.soar_client, "_get_es_finding_context", lambda: None)
    asset_response = mock.Mock()
    asset_response.json.return_value = {
        "configuration": {"ingest": {"es_security_domain": "threat"}}
    }
    monkeypatch.setattr(
        simple_app.soar_client, "get", mock.Mock(return_value=asset_response)
    )

    def upload_evidence(soar: SOARClient) -> None:
        soar.vault.create_attachment(123, b"evidence", "evidence.txt")
        soar.vault.add_attachment(
            123, "/tmp/evidence.txt", "evidence.txt", {"action": "manual upload"}
        )

    @simple_app.on_poll()
    def poll(params: OnPollParams, soar: SOARClient) -> Iterator[Container]:
        upload_evidence(soar)
        return iter(())

    @simple_app.on_es_poll()
    def es_poll(
        params: OnESPollParams, soar: SOARClient
    ) -> Generator[Finding, int | None]:
        upload_evidence(soar)
        yield from ()

    @simple_app.test_connectivity()
    def connectivity(soar: SOARClient) -> None:
        upload_evidence(soar)

    raw = simple_action_input.model_dump()
    raw.update(
        identifier=identifier,
        action=identifier.replace("_", " "),
        action_run_id=789,
        connector_run_id=789,
        parameters=[{}],
    )
    simple_app.handle(json.dumps(raw))

    assert simple_app.actions_manager.get_action_results()[-1].get_status()
    vault_backend.create_attachment.assert_called_once_with(
        123, b"evidence", "evidence.txt", None
    )
    vault_backend.add_attachment.assert_called_once_with(
        123, "/tmp/evidence.txt", "evidence.txt", {"action": "manual upload"}
    )


def test_action_context_clears_after_dispatch_failure(
    simple_app: App, simple_action_input: InputSpecification, monkeypatch
):
    def fail_dispatch(_input_data, *, handle=None):
        assert simple_app.soar_client._get_connector_run_context() == (
            789,
            "upload evidence",
        )
        raise RuntimeError("action dispatch failed")

    monkeypatch.setattr(simple_app.actions_manager, "handle", fail_dispatch)
    raw = simple_action_input.model_dump()
    raw.update(connector_run_id=789, action="upload evidence")

    with pytest.raises(RuntimeError, match="action dispatch failed"):
        simple_app.handle(json.dumps(raw))

    assert simple_app.soar_client._get_connector_run_context() is None


def test_handle_decrypts_sensitive_aliased_asset_field(
    example_app: App, simple_action_input: InputSpecification
):
    class TestAsset(BaseAsset):
        client_id: str
        secret_alias: str = AssetField(sensitive=True, alias="bearer_token")

    example_app.asset_cls = TestAsset
    asset_sink = mock.Mock()

    @example_app.action()
    def test_action(params: Params, asset: TestAsset) -> ActionOutput:
        asset_sink(
            client_id=asset.client_id,
            secret_alias=asset.secret_alias,
        )
        return ActionOutput()

    simple_action_input.config = AppConfig(
        app_version="1.0.0",
        directory=".",
        main_module="example_connector.py",
        client_id="test_client_id",
        bearer_token=encrypt("test_secret", simple_action_input.asset_id),
    )

    example_app.handle(simple_action_input.model_dump_json())

    asset_sink.assert_called_once_with(
        client_id="test_client_id",
        secret_alias="test_secret",
    )
    assert example_app._raw_asset_config["bearer_token"] == "test_secret"
    assert "secret_alias" not in example_app._raw_asset_config


def test_handle_asset_state(example_app: App, simple_action_input: InputSpecification):
    @example_app.action()
    def set_state(params: Params, asset: BaseAsset) -> ActionOutput:
        asset.auth_state["foo"] = 42
        asset.cache_state["hello"] = "world"
        return ActionOutput()

    @example_app.action()
    def get_state(params: Params, asset: BaseAsset) -> ActionOutput:
        assert asset.auth_state["foo"] == 42
        assert asset.cache_state["hello"] == "world"
        assert asset.ingest_state == {}
        return ActionOutput()

    simple_action_input.action = "set_state"
    simple_action_input.identifier = "set_state"
    _ = example_app.handle(simple_action_input.model_dump_json())
    assert example_app.actions_manager.get_action_results()[-1].status

    simple_action_input.action = "get_state"
    simple_action_input.identifier = "get_state"
    _ = example_app.handle(simple_action_input.model_dump_json())
    assert example_app.actions_manager.get_action_results()[-1].status


def test_app_state_encryption_defaults(
    example_app: App, simple_action_input: InputSpecification
):
    raw_state = _write_state_partitions(example_app, simple_action_input)

    assert _decrypt_state_partition(raw_state, "auth") == {"secret": "auth"}
    assert _decrypt_state_partition(raw_state, "cache") == {"visible": "cache"}
    assert _decrypt_state_partition(raw_state, "ingest") == {"visible": "ingest"}


def test_app_can_disable_cache_state_encryption(
    simple_action_input: InputSpecification,
):
    app = _make_state_encryption_app(encrypt_cache_state=False)

    raw_state = _write_state_partitions(app, simple_action_input)

    assert _decrypt_state_partition(raw_state, "auth") == {"secret": "auth"}
    assert raw_state["cache"] == {"visible": "cache"}
    assert _decrypt_state_partition(raw_state, "ingest") == {"visible": "ingest"}


def test_app_can_disable_ingest_state_encryption(
    simple_action_input: InputSpecification,
):
    app = _make_state_encryption_app(encrypt_ingest_state=False)

    raw_state = _write_state_partitions(app, simple_action_input)

    assert _decrypt_state_partition(raw_state, "auth") == {"secret": "auth"}
    assert _decrypt_state_partition(raw_state, "cache") == {"visible": "cache"}
    assert raw_state["ingest"] == {"visible": "ingest"}


def test_auth_state_stays_encrypted_when_cache_and_ingest_are_plaintext(
    simple_action_input: InputSpecification,
):
    app = _make_state_encryption_app(
        encrypt_cache_state=False, encrypt_ingest_state=False
    )

    raw_state = _write_state_partitions(app, simple_action_input)

    assert _decrypt_state_partition(raw_state, "auth") == {"secret": "auth"}
    assert raw_state["cache"] == {"visible": "cache"}
    assert raw_state["ingest"] == {"visible": "ingest"}


def test_app_does_not_accept_auth_state_encryption_flag():
    with pytest.raises(TypeError, match="encrypt_auth_state"):
        _make_state_encryption_app(encrypt_auth_state=False)


def test_decrypted_field_not_present(
    example_app: App, simple_action_input: InputSpecification
):
    class TestAsset(BaseAsset):
        client_id: str
        client_secret: str = AssetField(sensitive=True)

    example_app.asset_cls = TestAsset

    simple_action_input.config = AppConfig(
        app_version="1.0.0",
        directory=".",
        main_module="example_connector.py",
        client_id="test_client_id",
        # client_secret is not provided, so it should not be decrypted
    )

    with mock.patch.object(example_app.actions_manager, "handle") as mock_handle:
        example_app.handle(simple_action_input.model_dump_json())

    mock_handle.assert_called_once()
    # Ensure that the encrypted asset configs get decrypted correctly
    assert example_app._raw_asset_config.get("client_id") == "test_client_id"
    assert "client_secret" not in example_app._raw_asset_config


def test_handle_with_sensitive_field_no_errors(
    example_app: App, simple_action_input: InputSpecification
):
    """Test that blank sensitive asset fields work correctly during action execution without throwing errors."""

    class AssetWithSensitive(BaseAsset):
        username: str = AssetField(description="Username")
        password: str = AssetField(sensitive=True, description="Password")

    example_app.asset_cls = AssetWithSensitive

    @example_app.action()
    def test_action(params: Params, asset: AssetWithSensitive) -> ActionOutput:
        assert asset.username == "test_user"
        assert asset.password == ""

        return ActionOutput(
            message="Action completed successfully with sensitive fields"
        )

    simple_action_input.config = AppConfig(
        app_version="1.0",
        directory=".",
        main_module="example_connector.py",
        username="test_user",
        password="",
    )

    # Call handle - this should not throw any errors
    _ = example_app.handle(simple_action_input.model_dump_json())
    assert example_app.actions_manager.get_action_results()[-1].status
    assert example_app._raw_asset_config.get("password") == ""


def test_get_actions(example_app: App):
    @example_app.action()
    def action_handler(params: Params) -> ActionOutput:
        return ActionOutput()

    actions = example_app.get_actions()
    assert len(actions) == 1
    assert "action_handler" in actions
    assert actions["action_handler"] == action_handler


def test_adapt_action_result_with_empty_list_and_summary():
    class SummaryOutput(ActionOutput):
        count: int

    summary = SummaryOutput(count=5)
    actions_manager = ActionsManager()
    result = App._adapt_action_result(
        [],
        actions_manager,
        action_params=Params(),
        message="test",
        summary=summary,
    )

    assert result is True
    results = actions_manager.get_results()
    assert len(results) == 1
    assert results[0].get_data() == []
    assert results[0].get_summary() == {"count": 5}


def test_adapt_action_result_with_list_creates_single_result():
    class ItemOutput(ActionOutput):
        name: str

    actions_manager = ActionsManager()
    items = [ItemOutput(name="a"), ItemOutput(name="b"), ItemOutput(name="c")]
    result = App._adapt_action_result(
        items,
        actions_manager,
        action_params=Params(),
        message="found items",
    )

    assert result is True
    results = actions_manager.get_results()
    assert len(results) == 1
    assert results[0].message == "found items"
    assert len(results[0].get_data()) == 3
    assert results[0].get_data()[0] == {"name": "a"}
    assert results[0].get_data()[1] == {"name": "b"}
    assert results[0].get_data()[2] == {"name": "c"}


def test_adapt_action_result_with_list_and_summary():
    class ItemOutput(ActionOutput):
        value: int

    class SummaryOutput(ActionOutput):
        total: int

    actions_manager = ActionsManager()
    items = [ItemOutput(value=1), ItemOutput(value=2)]
    summary = SummaryOutput(total=2)
    result = App._adapt_action_result(
        items,
        actions_manager,
        action_params=Params(),
        message="ok",
        summary=summary,
    )

    assert result is True
    results = actions_manager.get_results()
    assert len(results) == 1
    assert len(results[0].get_data()) == 2
    assert results[0].get_summary() == {"total": 2}


def test_adapt_action_result_list_with_action_result_items():
    actions_manager = ActionsManager()
    ar = ActionResult(status=True, message="standalone")
    ar.add_data({"key": "value"})
    result = App._adapt_action_result(
        [ar],
        actions_manager,
        action_params=Params(),
        message="wrapper",
    )

    assert result is True
    results = actions_manager.get_results()
    assert len(results) == 2
    assert results[0].message == "standalone"
    assert results[0].get_data() == [{"key": "value"}]
    assert results[1].message == "wrapper"
    assert results[1].get_data() == []


def test_adapt_action_result_list_skips_unrecognized_items():
    actions_manager = ActionsManager()
    items = [
        "not an ActionOutput",
        ActionOutput(),
    ]
    result = App._adapt_action_result(
        items,
        actions_manager,
        action_params=Params(),
        message="mixed",
    )

    assert result is True
    results = actions_manager.get_results()
    assert len(results) == 1
    assert len(results[0].get_data()) == 1


def test_app_asset(app_with_simple_asset: App):
    """asset is a property which lazily parses the raw config on first access.
    Assert that it is not built until accessed, and it is built exactly once"""

    app_with_simple_asset._raw_asset_config = {"base_url": "https://example.com"}

    assert not hasattr(app_with_simple_asset, "_asset")
    asset = app_with_simple_asset.asset
    assert asset.base_url == "https://example.com"
    assert hasattr(app_with_simple_asset, "_asset")
    assert app_with_simple_asset.asset is asset


def test_appid_not_uuid():
    with pytest.raises(ValueError, match="Appid is not a valid uuid: invalid"):
        App(
            name="example_app",
            appid="invalid",
            app_type="sandbox",
            product_vendor="Splunk Inc.",
            logo="logo.svg",
            logo_dark="logo_dark.svg",
            product_name="Example App",
            publisher="Splunk Inc.",
        )

    with pytest.raises(
        ValueError,
        match="Appid is not a valid uuid: 00000000000000000000000000000000",
    ):
        App(
            name="example_app",
            appid="00000000000000000000000000000000",
            app_type="sandbox",
            product_vendor="Splunk Inc.",
            logo="logo.svg",
            logo_dark="logo_dark.svg",
            product_name="Example App",
            publisher="Splunk Inc.",
        )


def test_enable_webhooks(app_with_simple_asset: App):
    app_with_simple_asset.enable_webhooks(
        default_allowed_headers=["Authorization", "X-Forwarded-For"],
        default_requires_auth=False,
        default_ip_allowlist=["10.0.0.0/24"],
    )

    assert app_with_simple_asset.webhook_meta.model_dump() == {
        "handler": None,
        "requires_auth": False,
        "allowed_headers": ["Authorization", "X-Forwarded-For"],
        "ip_allowlist": ["10.0.0.0/24"],
        "routes": [],
    }


def test_register_webhook_without_enabling_webhooks_raises(app_with_simple_asset: App):
    with pytest.raises(
        RuntimeError,
        match="Webhooks are not enabled for this app",
    ):

        @app_with_simple_asset.webhook("example_webhook")
        def webhook_handler(request: WebhookRequest) -> WebhookResponse:
            return WebhookResponse.text_response("Hello, world!")


def test_handle_webhook(app_with_asset_webhook: App, mock_get_any_soar_call):
    response = app_with_asset_webhook.handle_webhook(
        method="GET",
        headers={},
        path_parts=["test_webhook"],
        query={},
        body=None,
        asset={"base_url": "https://example.com"},
        soar_rest_client=SoarRestClient(token="test_token", asset_id=1),
    )
    assert response["status_code"] == 200
    assert response["content"] == "Webhook received!"
    assert mock_get_any_soar_call.call_count == 1


@pytest.mark.parametrize("include_directory", [True, False])
def test_handle_webhook_get_webhook_url_without_action_config(
    app_with_asset_webhook: App,
    mock_get_any_soar_call,
    tmp_path: Path,
    include_directory,
):
    app = app_with_asset_webhook
    directory = f"microsoft365_{app.app_meta_info['appid']}"
    if include_directory:
        directory = "installed_microsoft365"
    app.app_meta_info["name"] = "Microsoft 365"
    manifest = {"name": "Microsoft 365", "appid": app.app_meta_info["appid"]}
    if include_directory:
        manifest["directory"] = directory
    responses = {
        "/rest/system_info": MockResponse(
            200, json={"base_url": "https://soar.example.com/"}
        ),
        "/rest/feature_flag/webhooks": MockResponse(
            200, json={"config": {"webhooks_port": 4500}}
        ),
    }
    login_response = MockResponse(
        200, headers={"Set-Cookie": "csrftoken=mocked_csrf_token; Path=/; HttpOnly"}
    )
    mock_get_any_soar_call.mock(
        side_effect=lambda request: responses.get(request.url.path, login_response)
    )

    @app.webhook("oauth_callback")
    def oauth_callback(request: WebhookRequest) -> WebhookResponse:
        return WebhookResponse.text_response(app.get_webhook_url("oauth_callback"))

    app.app_root = tmp_path / "apps" / directory / "1.4.2"
    client = SoarRestClient(token="test_token", asset_id=42)
    client.base_url = "https://soar.example.com/rest"
    with (
        mock.patch.object(app.actions_manager, "get_config", return_value=None),
        mock.patch.object(app.actions_manager, "get_app_json", return_value=manifest),
    ):
        response = app.handle_webhook(
            method="GET",
            headers={},
            path_parts=["oauth_callback"],
            query={},
            body=None,
            asset={"base_url": "https://example.com"},
            soar_rest_client=client,
        )

    assert response["status_code"] == 200
    assert response["content"] == (
        f"https://soar.example.com:4500/webhook/{directory}/42/oauth_callback"
    )


def test_handle_webhook_with_state(app_with_asset_webhook: App, mock_get_any_soar_call):
    @app_with_asset_webhook.webhook("stateful_webhook")
    def stateful_webhook(request: WebhookRequest) -> WebhookResponse:
        request.asset.cache_state["hello"] = "world"
        return WebhookResponse.json_response(dict(request.asset.cache_state))

    response = app_with_asset_webhook.handle_webhook(
        method="GET",
        headers={},
        path_parts=["stateful_webhook"],
        query={},
        body=None,
        asset={"base_url": "https://example.com"},
        soar_rest_client=SoarRestClient(token="test_token", asset_id="1"),
    )
    assert response["status_code"] == 200
    assert json.loads(response["content"]) == {"hello": "world"}
    assert mock_get_any_soar_call.call_count == 1


def test_handle_webhook_loads_existing_state(
    app_with_asset_webhook: App, mock_get_any_soar_call
):
    asset_id = "1"
    app_with_asset_webhook.actions_manager.save_state_to_file(
        asset_id, {"pre_existing": "state_value"}
    )

    @app_with_asset_webhook.webhook("check_state_webhook")
    def check_state_webhook(request: WebhookRequest) -> WebhookResponse:
        return WebhookResponse.json_response(
            {"loaded": app_with_asset_webhook.actions_manager.load_state()}
        )

    response = app_with_asset_webhook.handle_webhook(
        method="GET",
        headers={},
        path_parts=["check_state_webhook"],
        query={},
        body=None,
        asset={"base_url": "https://example.com"},
        soar_rest_client=SoarRestClient(token="test_token", asset_id=asset_id),
    )
    assert response["status_code"] == 200
    assert json.loads(response["content"])["loaded"] == {"pre_existing": "state_value"}


def test_handle_webhook_writes_plaintext_state_to_file(
    tmp_path: Path, mock_get_any_soar_call
):
    class Asset(BaseAsset):
        base_url: str

    app = _make_state_encryption_app(
        asset_cls=Asset, encrypt_cache_state=False, encrypt_ingest_state=False
    ).enable_webhooks()
    app.actions_manager.get_state_dir = lambda: str(tmp_path)

    @app.webhook("stateful_webhook")
    def stateful_webhook(request: WebhookRequest) -> WebhookResponse:
        request.asset.auth_state["secret"] = "auth"
        request.asset.cache_state["visible"] = "cache"
        request.asset.ingest_state["visible"] = "ingest"
        return WebhookResponse.json_response(dict(request.asset.cache_state))

    response = app.handle_webhook(
        method="GET",
        headers={},
        path_parts=["stateful_webhook"],
        query={},
        body=None,
        asset={"base_url": "https://example.com"},
        soar_rest_client=SoarRestClient(token="test_token", asset_id="1"),
    )

    raw_state = json.loads((tmp_path / "1_state.json").read_text())

    assert response["status_code"] == 200
    assert raw_state["cache"] == {"visible": "cache"}
    assert raw_state["ingest"] == {"visible": "ingest"}
    assert json.loads(encryption_helper.decrypt(raw_state["auth"], "1")) == {
        "secret": "auth"
    }
    assert mock_get_any_soar_call.call_count == 1


def test_handle_webhook_normalizes_querystring(
    app_with_asset_webhook: App, mock_get_any_soar_call
):
    @app_with_asset_webhook.webhook("test_webhook_with_query")
    def webhook_handler(request: WebhookRequest) -> WebhookResponse:
        assert request.query == {
            "string_param": ["value"],
            "list_param": ["value1", "value2"],
            "empty_param": [""],
        }
        return WebhookResponse.text_response("Webhook received!")

    response = app_with_asset_webhook.handle_webhook(
        method="GET",
        headers={},
        path_parts=["test_webhook_with_query"],
        query={
            "string_param": "value",
            "list_param": ["value1", "value2"],
            "empty_param": None,
        },
        body=None,
        asset={"base_url": "https://example.com"},
        soar_rest_client=SoarRestClient(token="test_token", asset_id=1),
    )
    assert response["status_code"] == 200
    assert response["content"] == "Webhook received!"
    assert mock_get_any_soar_call.call_count == 1


def test_handle_webhook_without_enabling_webhooks_raises(
    app_with_simple_asset: App,
):
    with pytest.raises(
        RuntimeError,
        match="Webhooks are not enabled for this app",
    ):
        app_with_simple_asset.handle_webhook(
            method="GET",
            headers={},
            path_parts=["example_webhook"],
            query={},
            body=None,
            asset={"base_url": "https://example.com"},
            soar_rest_client=SoarRestClient(token="test_token", asset_id=1),
        )


def test_handle_webhook_invalid_return_type_raises(
    app_with_asset_webhook: App, mock_get_any_soar_call
):
    @app_with_asset_webhook.webhook("example_webhook")
    def webhook_handler(request: WebhookRequest) -> str:
        return "This is not a valid response type"

    with pytest.raises(
        TypeError,
        match="must return a WebhookResponse",
    ):
        app_with_asset_webhook.handle_webhook(
            method="GET",
            headers={},
            path_parts=["example_webhook"],
            query={},
            body=None,
            asset={"base_url": "https://example.com"},
            soar_rest_client=SoarRestClient(token="test_token", asset_id=1),
        )


def test_handle_webhook_soar_client(
    app_with_asset_webhook: App, mock_get_any_soar_call, mock_delete_any_soar_call
):
    @app_with_asset_webhook.webhook("test_webhook_with_query")
    def webhook_handler(request: WebhookRequest, soar: SOARClient) -> WebhookResponse:
        assert request.query == {
            "string_param": ["value"],
            "list_param": ["value1", "value2"],
            "empty_param": [""],
        }
        soar.get("rest/version")
        soar.delete("rest/containers/1/artifacts/2")
        return WebhookResponse.text_response("Webhook received!")

    response = app_with_asset_webhook.handle_webhook(
        method="GET",
        headers={},
        path_parts=["test_webhook_with_query"],
        query={
            "string_param": "value",
            "list_param": ["value1", "value2"],
            "empty_param": None,
        },
        body=None,
        asset={"base_url": "https://example.com"},
        soar_rest_client=SoarRestClient(token="test_token", asset_id=1),
    )
    assert mock_get_any_soar_call.call_count == 2
    assert mock_delete_any_soar_call.call_count == 1
    assert response["status_code"] == 200
    assert response["content"] == "Webhook received!"


def test_create_soar_client_auth_object(auth_action_input):
    result = App.create_soar_client_auth_object(auth_action_input)
    assert isinstance(result, SOARClientAuth)
    assert result.username == "soar_local_admin"
    assert result.password == "password"


def test_create_soar_client_auth_token_object(auth_token_input):
    result = App.create_soar_client_auth_object(auth_token_input)
    assert isinstance(result, SOARClientAuth)
    assert result.base_url == "https://localhost:9999/"
    assert result.user_session_token == "example_token"


def test_get_webhook_url(app_with_asset_webhook: App, respx_mock):
    respx_mock.get(url__regex=r".*rest/system_info.*").respond(
        200,
        json={"base_url": "https://soar.example.com/"},
    )
    respx_mock.get(url__regex=r".*rest/feature_flag/webhooks.*").respond(
        200,
        json={"config": {"webhooks_port": 4500}},
    )

    app_with_asset_webhook.soar_client.update_client(
        SOARClientAuth(base_url="https://soar.example.com"),
        asset_id="123",
    )

    with (
        mock.patch.object(
            app_with_asset_webhook.actions_manager,
            "get_config",
            return_value={"directory": "my_test_app_dir"},
        ),
        mock.patch.object(
            app_with_asset_webhook.actions_manager,
            "get_app_json",
            return_value={"directory": "installed_app_dir"},
        ),
    ):
        url = app_with_asset_webhook.get_webhook_url("oauth/callback")

    assert (
        url
        == "https://soar.example.com:4500/webhook/my_test_app_dir/123/oauth/callback"
    )


@pytest.mark.parametrize("config", [{}, None])
@pytest.mark.parametrize(
    ("app_name", "expected_name"),
    [
        ("test_app_with_asset_webhook", "test_app_with_asset_webhook"),
        ("Microsoft 365", "microsoft365"),
        ("Test-App_2", "testapp_2"),
    ],
)
def test_get_webhook_url_without_directory(
    app_with_asset_webhook: App, respx_mock, config, app_name, expected_name
):
    app_with_asset_webhook.app_meta_info["name"] = app_name
    respx_mock.get(url__regex=r".*rest/system_info.*").respond(
        200,
        json={"base_url": "https://soar.example.com"},
    )
    respx_mock.get(url__regex=r".*rest/feature_flag/webhooks.*").respond(
        200,
        json={"config": {}},
    )

    app_with_asset_webhook.soar_client.update_client(
        SOARClientAuth(base_url="https://soar.example.com"),
        asset_id="456",
    )

    with mock.patch.object(
        app_with_asset_webhook.actions_manager,
        "get_config",
        return_value=config,
    ):
        url = app_with_asset_webhook.get_webhook_url("callback")

    expected_directory = (
        f"{expected_name}_{app_with_asset_webhook.app_meta_info['appid']}"
    )
    assert (
        url
        == f"https://soar.example.com:3500/webhook/{expected_directory}/456/callback"
    )


@pytest.mark.parametrize("config", [{}, None])
@pytest.mark.parametrize("app_name", ["", "!!!"])
def test_get_webhook_url_without_directory_rejects_unnormalizable_name(
    app_with_asset_webhook: App, respx_mock, config, app_name
):
    app_with_asset_webhook.app_meta_info["name"] = app_name
    respx_mock.get(url__regex=r".*rest/system_info.*").respond(
        200,
        json={"base_url": "https://soar.example.com"},
    )
    respx_mock.get(url__regex=r".*rest/feature_flag/webhooks.*").respond(
        200,
        json={"config": {}},
    )
    app_with_asset_webhook.soar_client.update_client(
        SOARClientAuth(base_url="https://soar.example.com"),
        asset_id="456",
    )

    with (
        mock.patch.object(
            app_with_asset_webhook.actions_manager,
            "get_config",
            return_value=config,
        ),
        mock.patch.object(
            app_with_asset_webhook.actions_manager,
            "get_app_json",
            return_value={},
        ),
        pytest.raises(ValueError, match="^Unable to determine app directory name$"),
    ):
        app_with_asset_webhook.get_webhook_url("callback")


@pytest.mark.parametrize("app_name", ["", "!!!"])
@pytest.mark.parametrize(
    ("config", "expected_directory"),
    [
        ({"directory": "action_app_dir"}, "action_app_dir"),
        ({}, "installed_app_dir"),
        (None, "installed_app_dir"),
        ({"other_setting": "value"}, "installed_app_dir"),
    ],
)
def test_get_webhook_url_known_directory_ignores_unnormalizable_name(
    app_with_asset_webhook: App, respx_mock, app_name, config, expected_directory
):
    app_with_asset_webhook.app_meta_info["name"] = app_name
    respx_mock.get(url__regex=r".*rest/system_info.*").respond(
        200,
        json={"base_url": "https://soar.example.com"},
    )
    respx_mock.get(url__regex=r".*rest/feature_flag/webhooks.*").respond(
        200,
        json={"config": {}},
    )
    app_with_asset_webhook.soar_client.update_client(
        SOARClientAuth(base_url="https://soar.example.com"),
        asset_id="456",
    )

    with (
        mock.patch.object(
            app_with_asset_webhook.actions_manager,
            "get_config",
            return_value=config,
        ),
        mock.patch.object(
            app_with_asset_webhook.actions_manager,
            "get_app_json",
            return_value={"directory": "installed_app_dir"},
        ),
    ):
        url = app_with_asset_webhook.get_webhook_url("callback")

    assert (
        url
        == f"https://soar.example.com:3500/webhook/{expected_directory}/456/callback"
    )


def test_get_webhook_port_fallback_on_non_200(app_with_asset_webhook: App):
    app_with_asset_webhook.soar_client.update_client(
        SOARClientAuth(base_url="https://soar.example.com"),
        asset_id="123",
    )

    mock_response = mock.MagicMock()
    mock_response.status_code = 404

    with mock.patch.object(
        app_with_asset_webhook.soar_client, "get", return_value=mock_response
    ):
        port = app_with_asset_webhook._get_webhook_port()

    assert port == 3500


def test_get_webhook_port_fallback_on_missing_port(app_with_asset_webhook: App):
    app_with_asset_webhook.soar_client.update_client(
        SOARClientAuth(base_url="https://soar.example.com"),
        asset_id="123",
    )

    mock_response = mock.MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {"config": {}}

    with mock.patch.object(
        app_with_asset_webhook.soar_client, "get", return_value=mock_response
    ):
        port = app_with_asset_webhook._get_webhook_port()

    assert port == 3500


def test_get_webhook_port_fallback_on_exception(app_with_asset_webhook: App):
    app_with_asset_webhook.soar_client.update_client(
        SOARClientAuth(base_url="https://soar.example.com"),
        asset_id="123",
    )

    with mock.patch.object(
        app_with_asset_webhook.soar_client,
        "get",
        side_effect=Exception("Network error"),
    ):
        port = app_with_asset_webhook._get_webhook_port()

    assert port == 3500


@pytest.mark.parametrize("phase", ["load", "handle", "save"])
@pytest.mark.parametrize("raise_error", [False, True])
def test_handle_webhook_isolates_native_stdout(
    app_with_asset_webhook: App,
    mock_get_any_soar_call,
    mocker,
    capfd,
    phase,
    raise_error,
):
    app = app_with_asset_webhook
    native_output = b"native-secret-canary"
    response = WebhookResponse.text_response("Webhook received!")

    def noisy_operation(*args, **kwargs):
        os.write(1, native_output)
        # No newline: the C output must be flushed before stdout is restored.
        ctypes.CDLL(None).printf(native_output)
        print("Python webhook log")
        if raise_error:
            raise RuntimeError("webhook failure")
        return response

    operations = {
        "load": mocker.patch.object(app, "_load_webhook_state"),
        "handle": mocker.patch.object(
            app.webhook_router, "handle_request", return_value=response
        ),
        "save": mocker.patch.object(app, "_save_webhook_state"),
    }
    operations[phase].side_effect = noisy_operation

    # Match the platform's Python-stream capture while exercising real FD writes.
    python_stdout = io.StringIO()
    python_stderr = io.StringIO()
    with redirect_stdout(python_stdout), redirect_stderr(python_stderr):
        if raise_error:
            with pytest.raises(RuntimeError, match="webhook failure"):
                app.handle_webhook(
                    method="GET",
                    headers={},
                    path_parts=["test_webhook"],
                    query={},
                    body=None,
                    asset={"base_url": "https://example.com"},
                    soar_rest_client=SoarRestClient(token="test_token", asset_id=1),
                )
        else:
            result = app.handle_webhook(
                method="GET",
                headers={},
                path_parts=["test_webhook"],
                query={},
                body=None,
                asset={"base_url": "https://example.com"},
                soar_rest_client=SoarRestClient(token="test_token", asset_id=1),
            )
            assert result == response.model_dump()

    os.write(1, b'{"stdout_restored": true}')
    output = capfd.readouterr()
    assert json.loads(output.out) == {"stdout_restored": True}
    assert output.err == ""
    assert python_stdout.getvalue() == "Python webhook log\n"
    assert python_stderr.getvalue() == (
        f"Captured {len(native_output) * 2} bytes of native stdout during webhook execution.\n"
    )
    assert "native-secret-canary" not in python_stdout.getvalue()
    assert "native-secret-canary" not in python_stderr.getvalue()
