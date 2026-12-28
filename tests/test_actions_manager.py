import os
from collections.abc import AsyncGenerator, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

import pytest
import pytest_mock

from soar_sdk.abstract import SOARClient
from soar_sdk.action_results import ActionOutput, ActionResult
from soar_sdk.actions_manager import ActionsManager
from soar_sdk.app import App
from soar_sdk.asset import AssetField, BaseAsset
from soar_sdk.input_spec import AppConfig, InputSpecification
from soar_sdk.params import Params
from tests.stubs import SampleActionParams


def test_get_action(simple_app: App):
    @simple_app.action()
    def some_action(params: Params, client) -> ActionOutput:
        pass

    assert simple_app.actions_manager.get_action("some_action") is some_action


def test_get_actions(simple_app: App):
    @simple_app.action()
    def some_action(params: Params, client) -> ActionOutput:
        pass

    assert simple_app.actions_manager.get_actions() == {"some_action": some_action}


def test_get_actions_meta_list(simple_app: App):
    @simple_app.action()
    def some_action(params: Params, client) -> ActionOutput:
        pass

    assert simple_app.actions_manager.get_actions_meta_list() == [some_action.meta]


def test_action_called_with_new_single_result_set(
    example_provider, simple_action_input
):
    action_result = ActionResult(True, "Testing function run")
    mock_function = mock.Mock(return_value=action_result)
    example_provider._actions["test_action"] = mock_function

    example_provider.handle(simple_action_input)

    assert mock_function.call_count == 1


def test_action_called_with_returned_simple_result(
    example_provider, simple_action_input
):
    mock_function = mock.Mock(return_value=(True, "Testing function run"))
    example_provider._actions["test_action"] = mock_function

    example_provider.handle(simple_action_input)

    assert mock_function.call_count == 1


def test_action_ca_fallback_uses_platform_path_after_asset_overrides(
    example_app: App,
    simple_action_input: InputSpecification,
    monkeypatch: pytest.MonkeyPatch,
    mocker: pytest_mock.MockerFixture,
):
    manager = example_app.actions_manager
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/platform.pem")
    captured = []

    @contextmanager
    def ca_defaults(bundle):
        captured.append((bundle, os.environ["REQUESTS_CA_BUNDLE"]))
        yield

    def run(_payload, _handle):
        monkeypatch.setenv("REQUESTS_CA_BUNDLE", "/asset.pem")
        manager.handle_action({})
        return "ok"

    @example_app.action()
    def test_action(params: Params) -> ActionOutput:
        return ActionOutput()

    mocker.patch.object(manager, "_handle_action", side_effect=run)
    mocker.patch.object(manager, "get_action_identifier", return_value="test_action")
    mocker.patch("soar_sdk.actions_manager._uses_platform_base_connector", True)
    mocker.patch(
        "soar_sdk.actions_manager.platform_ca_defaults", side_effect=ca_defaults
    )

    assert manager.handle(simple_action_input) == "ok"
    assert captured == [("/platform.pem", "/asset.pem")]
    assert manager._platform_ca_bundle is None


def test_action_called_with_multiple_results_set(
    example_app: App, simple_action_input: InputSpecification
):
    @example_app.action()
    def test_action(params: Params, soar: SOARClient) -> ActionOutput:
        action_result1 = ActionResult(True, "Testing function run 1")
        action_result2 = ActionResult(True, "Testing function run 2")
        example_app.actions_manager.add_result(action_result1)
        example_app.actions_manager.add_result(action_result2)
        return True, "Multiple action results set"

    example_app.handle(simple_action_input.model_dump_json())

    assert len(example_app.actions_manager.get_results()) == 3


def test_action_called_returning_iterator(
    example_app: App, simple_action_input: InputSpecification
):
    class IteratorOutput(ActionOutput):
        iteration: int

    @example_app.action()
    def test_action(params: Params, soar: SOARClient) -> Iterator[IteratorOutput]:
        for i in range(5):
            yield IteratorOutput(iteration=i)

    example_app.handle(simple_action_input.model_dump_json())

    results = example_app.actions_manager.get_results()
    assert len(results) == 1
    assert results[0].status
    assert len(results[0].get_data()) == 5
    assert results[0].get_data()[0] == {"iteration": 0}
    assert results[0].get_data()[4] == {"iteration": 4}


def test_async_action_called_returning_iterator(
    example_app: App, simple_action_input: InputSpecification
):
    class IteratorOutput(ActionOutput):
        iteration: int

    @example_app.action()
    async def test_action(
        params: Params, soar: SOARClient
    ) -> AsyncGenerator[IteratorOutput]:
        for i in range(5):
            yield IteratorOutput(iteration=i)

    example_app.handle(simple_action_input.model_dump_json())

    results = example_app.actions_manager.get_results()
    assert len(results) == 1
    assert results[0].status
    assert len(results[0].get_data()) == 5


def test_action_called_returning_list(
    example_app: App, simple_action_input: InputSpecification
):
    class IteratorOutput(ActionOutput):
        iteration: int

    @example_app.action()
    def test_action(params: Params, soar: SOARClient) -> list[IteratorOutput]:
        return [IteratorOutput(iteration=i) for i in range(5)]

    example_app.handle(simple_action_input.model_dump_json())

    results = example_app.actions_manager.get_results()
    assert len(results) == 1
    assert results[0].status
    assert len(results[0].get_data()) == 5
    assert results[0].get_data()[0] == {"iteration": 0}
    assert results[0].get_data()[4] == {"iteration": 4}


def test_async_action_called_returning_list(
    example_app: App, simple_action_input: InputSpecification
):
    class IteratorOutput(ActionOutput):
        iteration: int

    @example_app.action()
    async def test_action(params: Params, soar: SOARClient) -> list[IteratorOutput]:
        return [IteratorOutput(iteration=i) for i in range(5)]

    example_app.handle(simple_action_input.model_dump_json())

    results = example_app.actions_manager.get_results()
    assert len(results) == 1
    assert results[0].status
    assert len(results[0].get_data()) == 5


def test_action_returning_list_unflattened(
    example_app: App, simple_action_input: InputSpecification
):
    class IteratorOutput(ActionOutput):
        iteration: int

    @example_app.action(flatten_results=False)
    def test_action(params: Params, soar: SOARClient) -> list[IteratorOutput]:
        return [IteratorOutput(iteration=i) for i in range(3)]

    example_app.handle(simple_action_input.model_dump_json())

    results = example_app.actions_manager.get_results()
    assert len(results) == 3
    assert all(r.status for r in results)
    assert results[0].get_data() == [{"iteration": 0}]
    assert results[1].get_data() == [{"iteration": 1}]
    assert results[2].get_data() == [{"iteration": 2}]


def test_action_returning_iterator_unflattened(
    example_app: App, simple_action_input: InputSpecification
):
    class IteratorOutput(ActionOutput):
        iteration: int

    @example_app.action(flatten_results=False)
    def test_action(params: Params, soar: SOARClient) -> Iterator[IteratorOutput]:
        for i in range(3):
            yield IteratorOutput(iteration=i)

    example_app.handle(simple_action_input.model_dump_json())

    results = example_app.actions_manager.get_results()
    assert len(results) == 3
    assert all(r.status for r in results)
    assert results[0].get_data() == [{"iteration": 0}]
    assert results[2].get_data() == [{"iteration": 2}]


def test_action_returning_empty_list_unflattened(
    example_app: App, simple_action_input: InputSpecification
):
    class IteratorOutput(ActionOutput):
        iteration: int

    @example_app.action(flatten_results=False)
    def test_action(params: Params, soar: SOARClient) -> list[IteratorOutput]:
        return []

    example_app.handle(simple_action_input.model_dump_json())

    results = example_app.actions_manager.get_results()
    assert len(results) == 0


def test_action_called_with_default_message_set(
    example_app: App, simple_action_input: InputSpecification
):
    @example_app.action()
    def test_action(params: Params) -> ActionOutput:
        return ActionOutput()

    example_app.handle(simple_action_input.model_dump_json())

    assert len(example_app.actions_manager.get_results()) == 1
    assert example_app.actions_manager.get_results()[0].status


def test_action_called_with_timezone_asset(example_app: App):
    class AssetWithTimezones(BaseAsset):
        timezone: ZoneInfo
        timezone_with_default: ZoneInfo = AssetField(default=ZoneInfo("UTC"))

    example_app.asset_cls = AssetWithTimezones

    @example_app.action()
    def test_action(params: Params, asset: AssetWithTimezones) -> ActionOutput:
        assert asset.timezone == ZoneInfo("America/Denver")
        assert asset.timezone_with_default == ZoneInfo("UTC")
        return ActionOutput()

    action_input = InputSpecification(
        asset_id="1",
        identifier="test_action",
        action="test_action",
        config=AppConfig(
            app_version="1.0.0",
            directory=".",
            main_module="example_connector.py",
            timezone="America/Denver",
        ),
    )
    example_app.handle(action_input.model_dump_json())

    assert len(example_app.actions_manager.get_results()) == 1
    assert example_app.actions_manager.get_results()[0].status


def test_actions_provider_running_undefined_action(
    example_provider, simple_action_input
):
    example_provider._actions = {}

    with pytest.raises(RuntimeError):
        example_provider.handle(simple_action_input)


def test_app_connector_handle_action_runs_app_action(
    app_actions_manager: ActionsManager, mocker: pytest_mock.MockerFixture
):
    mocked_handler = mock.Mock()

    mocker.patch.object(
        app_actions_manager, "get_action_identifier", return_value="testing_handler"
    )
    mocker.patch.object(
        app_actions_manager,
        "get_actions",
        return_value={"testing_handler": mocked_handler},
    )

    app_actions_manager.handle_action({})

    assert mocked_handler.call_count == 1


def test_handle_action_handler_not_existing(
    app_actions_manager: ActionsManager, mocker: pytest_mock.MockerFixture
):
    mocker.patch.object(
        app_actions_manager,
        "get_action_identifier",
        return_value="not_existing_handler",
    )

    with pytest.raises(RuntimeError):
        app_actions_manager.handle_action({})


def test_handle_raises_validation_error(
    app_actions_manager: ActionsManager, mocker: pytest_mock.MockerFixture
):
    testing_handler = mock.Mock()
    testing_handler.meta.parameters = SampleActionParams

    mocker.patch.object(app_actions_manager, "get_action_identifier")
    mocker.patch.object(app_actions_manager, "get_action", return_value=testing_handler)
    save_progress_mock = mocker.patch.object(app_actions_manager, "save_progress")

    app_actions_manager.handle_action({"field1": "five"})
    assert save_progress_mock.call_count == 1


def test_app_connector_delegates_get_phantom_base_url():
    with mock.patch.object(
        ActionsManager,
        attribute="_get_phantom_base_url",
        return_value="some_url",
    ):
        assert ActionsManager.get_soar_base_url() == "some_url"


def test_app_connector_delegates_set_csrf_info(
    app_actions_manager: ActionsManager, mocker: pytest_mock.MockerFixture
):
    set_csrf_info = mocker.patch.object(app_actions_manager, "_set_csrf_info")

    app_actions_manager.set_csrf_info("", "")

    assert set_csrf_info.call_count == 1


def test_get_app_dir_broker(
    app_actions_manager: ActionsManager, mocker: pytest_mock.MockerFixture
):
    """Test get_app_dir return on broker."""
    mocker.patch("soar_sdk.actions_manager.is_onprem_broker_install", return_value=True)

    app_dir = "/splunk_data/apps/test_app/1.0.0"
    mocker.patch.dict("os.environ", {"APP_HOME": app_dir})

    assert app_actions_manager.get_app_dir() == app_dir


def test_get_app_dir_non_broker(
    app_actions_manager: ActionsManager, mocker: pytest_mock.MockerFixture
):
    """Test get_app_dir return on non-broker."""
    mocker.patch(
        "soar_sdk.actions_manager.is_onprem_broker_install", return_value=False
    )

    super_mock = mocker.patch(
        "soar_sdk.shims.phantom.base_connector.BaseConnector.get_app_dir",
        return_value="/opt/phantom/apps/test_app",
        create=True,
    )

    assert app_actions_manager.get_app_dir() == "/opt/phantom/apps/test_app"
    super_mock.assert_called_once()


def test_override_app_dir(app_actions_manager: ActionsManager, tmp_path: Path):
    app_actions_manager.override_app_dir(tmp_path)
    assert app_actions_manager.get_app_dir() == tmp_path.as_posix()


def test_state_file_operations(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
):
    mocker.patch.object(
        app_actions_manager, "get_state_dir", return_value=str(tmp_path)
    )

    asset_id = "test_asset_123"
    test_state = {"oauth": {"access_token": "test_token"}}

    app_actions_manager.save_state_to_file(asset_id, test_state)

    loaded_state = app_actions_manager.load_state_from_file(asset_id)
    assert loaded_state == test_state


def test_load_state_from_file_not_exists(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
):
    mocker.patch.object(
        app_actions_manager, "get_state_dir", return_value=str(tmp_path)
    )

    loaded_state = app_actions_manager.load_state_from_file("nonexistent_asset")
    assert loaded_state == {}


def test_save_state_to_file_cleans_up_on_error(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
):
    mocker.patch.object(
        app_actions_manager, "get_state_dir", return_value=str(tmp_path)
    )

    mocker.patch("shutil.move", side_effect=OSError("Simulated move failure"))

    import pytest

    with pytest.raises(OSError, match="Simulated move failure"):
        app_actions_manager.save_state_to_file("test_asset", {"key": "value"})

    temp_files = list(tmp_path.glob("tmp*"))
    assert len(temp_files) == 0


def test_save_state_to_file_handles_missing_temp_file_on_error(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
):
    mocker.patch.object(
        app_actions_manager, "get_state_dir", return_value=str(tmp_path)
    )

    def move_and_delete_temp(src, dst):
        Path(src).unlink()
        raise OSError("Simulated move failure after temp deleted")

    mocker.patch("shutil.move", side_effect=move_and_delete_temp)

    import pytest

    with pytest.raises(OSError, match="Simulated move failure"):
        app_actions_manager.save_state_to_file("test_asset", {"key": "value"})


def test_reload_state_from_file(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
):
    mocker.patch.object(
        app_actions_manager, "get_state_dir", return_value=str(tmp_path)
    )

    asset_id = "test_asset_456"
    test_state = {"oauth": {"access_token": "refreshed_token"}}

    app_actions_manager.save_state_to_file(asset_id, test_state)

    result = app_actions_manager.reload_state_from_file(asset_id)

    assert result == test_state
    assert app_actions_manager.load_state() == test_state


def test_reload_state_from_file_empty(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
    tmp_path: Path,
):
    mocker.patch.object(
        app_actions_manager, "get_state_dir", return_value=str(tmp_path)
    )

    result = app_actions_manager.reload_state_from_file("nonexistent_asset")

    assert result == {}


def test_should_use_es_poll_when_disabled(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
):
    """Test _should_use_es_poll returns False when supports_es_polling is False."""
    app_actions_manager.supports_es_polling = False
    assert app_actions_manager._should_use_es_poll() is False


def test_should_use_es_poll_when_no_config(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
):
    """Test _should_use_es_poll returns False when config is empty."""
    app_actions_manager.supports_es_polling = True
    mocker.patch.object(app_actions_manager, "get_config", return_value={})
    assert app_actions_manager._should_use_es_poll() is False


def test_should_use_es_poll_when_no_ingest_config(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
):
    """Test _should_use_es_poll returns False when ingest config is missing."""
    app_actions_manager.supports_es_polling = True
    mocker.patch.object(app_actions_manager, "get_config", return_value={"other": {}})
    assert app_actions_manager._should_use_es_poll() is False


def test_should_use_es_poll_when_use_es_ingest_false(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
):
    """Test _should_use_es_poll returns False when use_es_ingest is False."""
    app_actions_manager.supports_es_polling = True
    mocker.patch.object(
        app_actions_manager,
        "get_config",
        return_value={"ingest": {"use_es_ingest": False}},
    )
    assert app_actions_manager._should_use_es_poll() is False


def test_should_use_es_poll_when_enabled(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
):
    """Test _should_use_es_poll returns True when properly configured."""
    app_actions_manager.supports_es_polling = True

    mock_client = mock.Mock(spec=SOARClient)
    mock_response = mock.Mock()
    mock_response.json.return_value = {
        "configuration": {"ingest": {"use_es_ingest": True}}
    }
    mock_client.get.return_value = mock_response
    app_actions_manager.set_soar_client(mock_client)

    assert app_actions_manager._should_use_es_poll() is True


def test_should_use_es_poll_when_api_fails(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
):
    """Test _should_use_es_poll returns False when the REST API call fails."""
    app_actions_manager.supports_es_polling = True

    mock_client = mock.Mock(spec=SOARClient)
    mock_client.get.side_effect = Exception("connection error")
    app_actions_manager.set_soar_client(mock_client)

    assert app_actions_manager._should_use_es_poll() is False


def test_handle_action_routes_on_poll_to_on_es_poll(
    app_actions_manager: ActionsManager,
    mocker: pytest_mock.MockerFixture,
):
    """Test that on_poll is routed to on_es_poll when ES ingest is enabled."""
    on_es_poll_handler = mock.Mock()
    on_es_poll_handler.meta.parameters = Params

    mocker.patch.object(
        app_actions_manager, "get_action_identifier", return_value="on_poll"
    )
    mocker.patch.object(app_actions_manager, "_should_use_es_poll", return_value=True)
    mocker.patch.object(
        app_actions_manager, "get_action", return_value=on_es_poll_handler
    )

    app_actions_manager.handle_action({})

    app_actions_manager.get_action.assert_called_with("on_es_poll")
    assert on_es_poll_handler.call_count == 1
