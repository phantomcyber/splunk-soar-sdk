import inspect
import sys
import types
from unittest import mock
from uuid import uuid4

import httpx2
import pytest
import pytest_mock

from soar_sdk.abstract import SOARClient
from soar_sdk.action_results import ActionOutput
from soar_sdk.app import App
from soar_sdk.exceptions import ActionFailure, ActionRegistrationError
from soar_sdk.meta.actions import ActionLock
from soar_sdk.params import Param, Params
from tests.stubs import SampleActionParams, SampleNestedOutput, SampleOutput


class SampleParams(Params):
    int_value: int = Param(description="Integer Value")
    str_value: str = Param(description="String Value")
    pass_value: str = Param(description="Password Value", sensitive=True)
    bool_value: bool = Param(description="Boolean Value")


@pytest.fixture
def sample_params() -> SampleParams:
    return SampleParams(
        int_value=1,
        str_value="test",
        pass_value="<PASSWORD>",
        bool_value=True,
    )


@pytest.fixture
def sample_output() -> SampleOutput:
    return SampleOutput(
        string_value="test",
        int_value=1,
        list_value=["a", "b"],
        bool_value=True,
        nested_value=SampleNestedOutput(bool_value=True),
    )


def test_action_decoration_fails_without_params(simple_app):
    with pytest.raises(TypeError, match=r".*must accept at least"):

        @simple_app.action()
        def action_function_no_params() -> ActionOutput:
            pass


def test_action_decoration_fails_without_params_type_set(simple_app):
    with pytest.raises(TypeError, match=r".*no params type set"):

        @simple_app.action()
        def action_function_no_params_type(params) -> ActionOutput:
            pass


def test_action_decoration_fails_with_params_not_inheriting_from_Params(simple_app):
    class SomeClass:
        pass

    with pytest.raises(TypeError, match=r".*Proper params type for action"):

        @simple_app.action()
        def action_with_bad_params_type(params: SomeClass):
            pass


def test_action_decoration_passing_params_type_as_hint(simple_app):
    @simple_app.action()
    def foo(params: SampleActionParams, soar: SOARClient) -> ActionOutput:
        assert True

    foo(SampleActionParams())


def test_action_decoration_passing_params_type_as_argument(simple_app):
    @simple_app.action(params_class=SampleActionParams)
    def foo(params, soar: SOARClient) -> ActionOutput:
        assert True

    foo(SampleActionParams())


def test_action_run_fails_with_wrong_params_type_passed(simple_app):
    @simple_app.action()
    def action_example(params: Params, soar: SOARClient) -> ActionOutput:
        pass

    with pytest.raises(TypeError, match=r".*not inheriting from Params"):
        action_example("")


def test_action_call_with_params(simple_app: App, sample_params: SampleParams):
    @simple_app.action()
    def action_function(params: SampleParams, soar: SOARClient) -> ActionOutput:
        assert params.int_value == 1
        assert params.str_value == "test"
        assert params.pass_value == "<PASSWORD>"
        assert params.bool_value

    client_mock = mock.Mock(spec=SOARClient)
    action_function(sample_params, soar=client_mock)


def test_action_call_with_params_dict(simple_app, sample_params):
    @simple_app.action()
    def action_function(params: SampleParams, soar: SOARClient) -> ActionOutput:
        assert params.int_value == 1
        assert params.str_value == "test"
        assert params.pass_value == "<PASSWORD>"
        assert params.bool_value

    client_mock = mock.Mock(spec=SOARClient)

    action_function(sample_params, soar=client_mock)


def test_action_call_with_state(simple_app, sample_params):
    initial_state = {"key": "initial"}
    updated_state = {"key": "updated"}

    @simple_app.action()
    def action_function(params: SampleParams, soar: SOARClient) -> ActionOutput:
        assert soar.ingestion_state == initial_state
        assert soar.auth_state == initial_state
        assert soar.asset_cache == initial_state

        soar.ingestion_state = updated_state
        soar.auth_state = updated_state
        soar.asset_cache = updated_state

    client_mock = mock.Mock(spec=SOARClient)

    client_mock.ingestion_state = initial_state
    client_mock.auth_state = initial_state
    client_mock.asset_cache = initial_state

    action_function(sample_params, soar=client_mock)

    assert client_mock.ingestion_state == updated_state
    assert client_mock.auth_state == updated_state
    assert client_mock.asset_cache == updated_state


def test_app_action_simple_declaration(simple_app: App):
    @simple_app.action()
    def some_handler(params: Params) -> ActionOutput: ...

    assert len(simple_app.actions_manager.get_actions()) == 1
    assert "some_handler" in simple_app.actions_manager.get_actions()


def test_action_decoration_with_meta(simple_app: App):
    @simple_app.action(name="Test Function", identifier="test_function_id")
    def foo(params: Params) -> ActionOutput:
        """
        This action does nothing for now.
        """
        pass

    assert sorted(foo.meta.model_dump().keys()) == sorted(
        [
            "action",
            "identifier",
            "description",
            "verbose",
            "type",
            "parameters",
            "read_only",
            "output",
            "versions",
        ]
    )

    assert foo.meta.action == "Test Function"
    assert foo.meta.description == "This action does nothing for now."
    assert simple_app.actions_manager.get_action("test_function_id") == foo


def test_action_decoration_with_render_as(simple_app: App):
    @simple_app.action(
        name="Test Function", identifier="test_function_id", render_as="table"
    )
    def foo(params: Params) -> ActionOutput:
        """
        This action does nothing for now.
        """
        pass

    assert sorted(foo.meta.model_dump().keys()) == sorted(
        [
            "action",
            "identifier",
            "description",
            "verbose",
            "type",
            "parameters",
            "read_only",
            "output",
            "versions",
            "render",
        ]
    )

    assert foo.meta.action == "Test Function"
    assert foo.meta.description == "This action does nothing for now."
    assert simple_app.actions_manager.get_action("test_function_id") == foo


def test_action_with_bad_render_as(simple_app: App):
    with pytest.raises(
        ValueError,
        match="Please only specify render_as as 'table' or 'json' or 'custom'.",
    ):

        @simple_app.action(
            name="Test Function", identifier="test_function_id", render_as="bad"
        )
        def foo(params: Params) -> ActionOutput:
            pass


def test_action_decoration_uses_function_name_for_action_name(simple_app):
    @simple_app.action()
    def action_function(params: Params) -> ActionOutput:
        pass

    assert action_function.meta.action == "action function"


def test_action_decoration_uses_meta_identifier_for_action_name(simple_app):
    @simple_app.action(identifier="some_identifier")
    def action_function(params: Params) -> ActionOutput:
        pass

    assert action_function.meta.action == "some identifier"


def test_action_with_mocked_client(simple_app, sample_params):
    @simple_app.action()
    def action_function(params: SampleParams, soar: SOARClient) -> ActionOutput:
        container_id = str(soar.get_executing_container_id())
        asset_id = soar.get_asset_id()
        soar.set_summary(f"Asset ID is: {asset_id} and Container ID is: {container_id}")

    client_mock = mock.Mock(spec=SOARClient)

    action_function(sample_params, soar=client_mock)

    assert client_mock.set_summary.call_count == 1


def test_action_decoration_fails_without_return_type(simple_app):
    with pytest.raises(TypeError, match=r".*must specify.*return type"):

        @simple_app.action()
        def action_function(params: Params, soar: SOARClient):
            pass


def test_action_decoration_fails_with_return_type_not_inheriting_from_ActionOutput(
    simple_app,
):
    class SomeClass:
        pass

    with pytest.raises(TypeError, match=r".*Return type.*must be derived"):

        @simple_app.action()
        def action_function(params: Params, soar: SOARClient) -> SomeClass:
            pass


def test_action_cannot_be_test_connectivity(simple_app):
    with pytest.raises(TypeError, match=r".*test_connectivity.*reserved"):

        @simple_app.action()
        def test_connectivity(params: Params, soar: SOARClient) -> ActionOutput:
            pass


def test_action_names_must_be_unique(simple_app: App):
    @simple_app.action(identifier="test_function_id")
    def action_test(params: Params) -> ActionOutput:
        pass

    with pytest.raises(TypeError, match=r".*already used"):

        @simple_app.action(identifier="test_function_id")
        def other_action_test(params: Params) -> ActionOutput:
            pass


def test_action_decoration_passing_output_type_as_hint(simple_app):
    @simple_app.action()
    def foo(params: SampleActionParams, soar: SOARClient) -> SampleOutput:
        assert True

    foo(SampleActionParams())


def test_action_decoration_passing_output_type_as_argument(simple_app):
    @simple_app.action(output_class=SampleOutput)
    def foo(params: SampleActionParams, soar: SOARClient):
        assert True

    foo(SampleActionParams())


def test_action_failure_raised(simple_app: App, sample_params: SampleParams):
    @simple_app.action()
    def action_function(params: SampleParams, soar: SOARClient) -> ActionOutput:
        raise ActionFailure("Action failed")

    password = sample_params.pass_value
    assert action_function(sample_params, soar=simple_app.soar_client) is False
    (result,) = simple_app.actions_manager.get_results()
    assert result.get_status() is False
    assert result.get_message() == "Action failure in action function: Action failed"
    assert result.get_param() == sample_params.model_dump() | {"pass_value": "********"}
    assert result.get_data() == []
    assert sample_params.pass_value == password


def test_other_failure_raised(simple_app: App):
    @simple_app.action()
    def action_function(params: Params, soar: SOARClient) -> ActionOutput:
        raise ValueError("Value error occurred")

    result = action_function(Params(), soar=simple_app.soar_client)

    assert not result


def test_client_get(simple_app: App, mock_get_any_soar_call):
    @simple_app.action()
    def action_function(params: Params, soar: SOARClient) -> ActionOutput:
        soar.get("rest/version")
        return ActionOutput()

    result = action_function(Params(), soar=simple_app.soar_client)
    assert result
    assert mock_get_any_soar_call.called


def test_client_post(simple_app: App, mock_post_any_soar_call):
    @simple_app.action()
    def action_function(params: Params, soar: SOARClient) -> ActionOutput:
        soar.post("rest/version")
        assert result
        return ActionOutput()

    result = action_function(Params(), soar=simple_app.soar_client)
    assert mock_post_any_soar_call.called


def test_client_put(simple_app: App, mock_put_any_call):
    @simple_app.action()
    def action_function(params: Params, soar: SOARClient) -> ActionOutput:
        soar.put("rest/version")
        assert result
        return ActionOutput()

    result = action_function(Params(), soar=simple_app.soar_client)
    assert mock_put_any_call.called


def test_delete(
    simple_app: App,
    mock_delete_any_soar_call,
):
    class TestClient(SOARClient):
        @property
        def client(self):
            return httpx2.Client(base_url="https://example.com", verify=False)

        def update_client(self, soar_auth, asset_id):
            pass

    @simple_app.action()
    def delete_action(params: Params, soar: SOARClient) -> ActionOutput:
        soar.delete("/some/delete/endpoint")
        assert result
        return ActionOutput()

    result = delete_action(
        SampleParams(int_value=1, str_value="test", pass_value="test", bool_value=True),
        soar=TestClient(),
    )
    assert mock_delete_any_soar_call.call_count == 1


def test_direct_action_registration(simple_app: App):
    from tests.mocks.importable_action import importable_action

    registered_action = simple_app.register_action(
        importable_action,
        identifier="register_direct_callable",
    )

    assert registered_action.meta.read_only is False


def test_action_defaults_to_not_read_only(simple_app: App):
    @simple_app.action()
    def action_function(params: Params) -> ActionOutput:
        return ActionOutput()

    assert action_function.meta.read_only is False


def test_register_action_basic(simple_app: App):
    from tests.mocks.importable_action import importable_action

    registered_action = simple_app.register_action(
        importable_action,
        name="Importable Action",
        identifier="importable_action",
        description="An importable action for testing",
        verbose="This is a verbose description",
        action_type="investigate",
    )

    # Verify the action was registered
    assert registered_action is not None
    assert hasattr(registered_action, "meta")
    assert registered_action.meta.action == "Importable Action"
    assert registered_action.meta.identifier == "importable_action"
    assert registered_action.meta.description == "An importable action for testing"
    assert registered_action.meta.verbose == "This is a verbose description"
    assert registered_action.meta.type == "investigate"
    assert registered_action.meta.read_only is False

    # Verify the action is in the app's actions
    actions = simple_app.get_actions()
    assert "importable_action" in actions
    assert actions["importable_action"] == registered_action


def test_register_action_with_lock(simple_app: App):
    def locked_action(params: Params) -> ActionOutput:
        return ActionOutput()

    registered_action = simple_app.register_action(
        locked_action,
        identifier="locked_action",
        lock=ActionLock(
            data_path="configuration.server",
            timeout=600,
        ),
    )

    assert registered_action.meta.model_dump()["lock"] == {
        "enabled": True,
        "concurrency": False,
        "data_path": "configuration.server",
        "timeout": 600,
    }


@pytest.mark.parametrize(
    "action_import",
    (
        "mocks.importable_action.importable_action",
        "mocks.importable_action:importable_action",
        "mocks/importable_action.py:importable_action",
    ),
)
def test_import_path_action_registration(action_import: str, simple_app: App):
    action_id = str(uuid4())
    simple_app.register_action(
        action_import,
        identifier=action_id,
    )
    actions = simple_app.actions_manager.get_actions()
    assert action_id in actions


@pytest.mark.parametrize(
    "action_import",
    (
        "abcd.efgh:importable_action",
        "abcd.efgh.importable_action",
        "tuv/wxyz:importable_action",
        "tuv/wxyz.py:importable_action",
        "mocks.importable_action:abcdef",
        "mocks.importable_action.ghijkl",
        "mocks/importable_action.py:mnopqr",
    ),
)
def test_action_bad_path(action_import: str, simple_app: App):
    with pytest.raises(ActionRegistrationError):
        simple_app.register_action(action_import)


def test_register_action_with_view_handler(simple_app: App):
    from tests.mocks.importable_action import importable_action, importable_view_handler

    original_signature = inspect.signature(importable_view_handler)
    assert len(original_signature.parameters) == 1

    module_name = importable_view_handler.__module__
    assert module_name in sys.modules

    # Register the importable action with view handler
    registered_action = simple_app.register_action(
        importable_action,
        name="Importable Action with View",
        view_handler=importable_view_handler,
        view_template="sample_template.html",
    )

    # Verify the action was registered with view handler
    assert registered_action.meta.view_handler is not None
    module = sys.modules[module_name]
    replaced_function = getattr(module, importable_view_handler.__name__)

    assert replaced_function is not importable_view_handler

    # The @wraps decorator preserves the original signature for inspect.signature()
    # but the actual callable code should have the wrapper signature
    if isinstance(replaced_function, types.FunctionType):
        code_args = replaced_function.__code__.co_varnames[
            : replaced_function.__code__.co_argcount
        ]
        assert code_args == ("action", "all_app_runs", "context")
        assert replaced_function.__code__.co_argcount == 3

    # Additional verification: the action should be properly registered
    actions = simple_app.get_actions()
    assert "importable_action" in actions


def test_register_action_with_view_handler_str(simple_app: App):
    # Register the importable action with view handler
    registered_action = simple_app.register_action(
        "mocks.importable_action:importable_action",
        name="Importable Action with View",
        view_handler="mocks.importable_action:importable_view_handler",
        view_template="sample_template.html",
    )

    # Verify the action was registered with view handler
    assert registered_action.meta.view_handler is not None

    # Additional verification: the action should be properly registered
    actions = simple_app.get_actions()
    assert "importable_action" in actions


def test_register_action_with_view_handler_empty_module(simple_app: App):
    from tests.mocks.importable_action import importable_action, importable_view_handler

    importable_view_handler.__module__ = ""

    registered_action = simple_app.register_action(
        importable_action,
        name="Importable Action with Empty Module View",
        view_handler=importable_view_handler,
        view_template="sample_template.html",
    )

    assert registered_action.meta.view_handler is not None


def test_register_action_with_view_handler_module_not_in_sys_modules(simple_app: App):
    from tests.mocks.importable_action import importable_action

    # Create a view handler with a fake module name
    def fake_module_view_handler(output: list[ActionOutput]) -> dict:
        return {"data": "test"}

    fake_module_view_handler.__module__ = "nonexistent.fake.module"

    with pytest.raises(ActionRegistrationError):
        simple_app.register_action(
            importable_action,
            name="Importable Action with Fake Module View",
            view_handler=fake_module_view_handler,
            view_template="sample_template.html",
        )


def test_empty_list_output(simple_app: App, mocker: pytest_mock.MockerFixture):
    @simple_app.action()
    def action_example(params: Params, soar: SOARClient) -> list[ActionOutput]:
        return []

    add_result_mock = mocker.patch.object(simple_app.actions_manager, "add_result")
    result = action_example(Params(), soar=simple_app.soar_client)
    assert result is True
    assert add_result_mock.call_count == 1


def test_list_output_with_summary(simple_app: App, mocker: pytest_mock.MockerFixture):
    @simple_app.action()
    def action_example(params: Params, soar: SOARClient) -> list[ActionOutput]:
        soar.set_summary(ActionOutput())
        return [ActionOutput()]

    set_summary_mock = mocker.patch.object(simple_app.soar_client, "set_summary")
    result = action_example(Params(), soar=simple_app.soar_client)
    assert result is True
    assert set_summary_mock.call_count == 1
