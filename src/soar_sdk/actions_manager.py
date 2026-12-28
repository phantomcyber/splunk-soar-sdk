__lazy_modules__ = {
    "json",
    "os",
    "pathlib",
    "shutil",
    "soar_sdk.abstract",
    "soar_sdk._platform_ca",
    "soar_sdk.compat",
    "soar_sdk.field_utils",
    "soar_sdk.input_spec",
    "soar_sdk.logging",
    "soar_sdk.meta.actions",
    "soar_sdk.shims.phantom.action_result",
    "soar_sdk.shims.phantom.base_connector",
    "soar_sdk.shims.phantom.install_info",
    "soar_sdk.shims.phantom_common.encryption.encryption_manager_factory",
    "soar_sdk.types",
    "tempfile",
    "typing",
}

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from soar_sdk.abstract import SOARClient

from soar_sdk._platform_ca import platform_ca_defaults
from soar_sdk.compat import remove_when_soar_newer_than
from soar_sdk.field_utils import parse_json_schema_extra
from soar_sdk.input_spec import InputSpecification
from soar_sdk.logging import format_validation_error, getLogger
from soar_sdk.meta.actions import ActionMeta
from soar_sdk.shims.phantom.action_result import ActionResult as PhantomActionResult
from soar_sdk.shims.phantom.base_connector import (
    BaseConnector,
)
from soar_sdk.shims.phantom.base_connector import (
    _soar_is_available as _uses_platform_base_connector,
)
from soar_sdk.shims.phantom.install_info import is_onprem_broker_install
from soar_sdk.shims.phantom_common.encryption.encryption_manager_factory import (
    platform_encryption_backend,
)
from soar_sdk.types import Action

logger = getLogger()


class ActionsManager(BaseConnector):
    """Manages the execution of an action."""

    def __init__(self) -> None:
        super().__init__()

        self._actions: dict[str, Action] = {}
        self.__app_dir: Path | None = None
        self.supports_es_polling: bool = False
        self._soar_client: SOARClient | None = None
        self._enable_action_param_encryption: bool = False
        self._action_param_dec_key: str | None = None
        self._platform_ca_bundle: str | None = None

    def set_soar_client(self, client: "SOARClient") -> None:
        """Set the SOAR client reference for making REST API calls."""
        self._soar_client = client

    def get_action(self, identifier: str) -> Action | None:
        """Convenience method for getting an Action callable from its identifier.

        Returns None if there are no actions managed by this object matching the given
        identifier.
        """
        return self.get_actions().get(identifier)

    def get_actions(self) -> dict[str, Action]:
        """Get a dictionary mapping from identifier to Action callables."""
        return self._actions

    def get_actions_meta_list(self) -> list[ActionMeta]:
        """Get a list of the ActionMeta objects associated with this object's Actions."""
        return [action.meta for action in self.get_actions().values()]

    def set_action(self, action_identifier: str, wrapped_function: Action) -> None:
        """Sets the handler for the function that can be called by the BaseConnector.

        The wrapped function called by the BaseConnector will be called using the old
        backward-compatible declaration.

        :param action_identifier: name of the action
        :param wrapped_function: the wrapped function that should
                                 be called by the BaseConnector
        :return: None
        """
        self._actions[action_identifier] = wrapped_function

    def handle(self, input_data: InputSpecification, handle: int | None = None) -> str:
        """Runs handling of the input data on connector."""
        self._enable_action_param_encryption = (
            input_data.enable_action_parameter_encryption
        )
        self._action_param_dec_key = input_data.dec_key
        action_id = input_data.identifier
        if self.get_action(action_id):
            self.print_progress_message = True
            # Capture SOAR's path before BaseConnector applies global and asset overrides.
            if _uses_platform_base_connector:
                self._platform_ca_bundle = os.environ.get("REQUESTS_CA_BUNDLE")
            try:
                return self._handle_action(input_data.model_dump_json(), handle or 0)
            finally:
                self._platform_ca_bundle = None
        else:
            raise RuntimeError(
                f"Action {action_id} not recognized"
            )  # TODO: replace with a valid lack of action handling

    def handle_action(self, param: dict[str, Any]) -> None:
        """The central action execution function BaseConnector expects to be overridden.

        Given the input parameter dictionary from Splunk SOAR, find the Action function
        referred to by the input, parse the parameters into the appropriate Pydantic model,
        and execute the action.
        """
        # Get the action that we are supposed to execute for this App Run
        action_id = self.get_action_identifier()
        logger.debug(f"action_id {action_id}")

        if action_id == "on_poll" and self._should_use_es_poll():
            action_id = "on_es_poll"
            logger.info("Using ES poll")

        if handler := self.get_action(action_id):
            # Native BaseConnector decrypts parameters during validation before
            # calling handle_action. Only the development shim needs this pass.
            if (
                not _uses_platform_base_connector
                and self._enable_action_param_encryption
                and self._action_param_dec_key
            ):
                for field_name, field in handler.meta.parameters.model_fields.items():
                    key = field.alias or field_name
                    if parse_json_schema_extra(field.json_schema_extra).get(
                        "sensitive"
                    ) and param.get(key):
                        param[key] = platform_encryption_backend.decrypt(
                            param[key], self._action_param_dec_key
                        )
            try:
                params = handler.meta.parameters.model_validate(param)
            except ValueError as e:
                details = format_validation_error(e, handler.meta.parameters)
                self.save_progress(
                    f"Validation Error - the params data for action could not be parsed:\n{details}"
                )
                return
            with platform_ca_defaults(self._platform_ca_bundle):
                handler(params)

        else:
            raise RuntimeError(f"Action {action_id} not found.")

    def _should_use_es_poll(self) -> bool:
        """Check if we should route on_poll to on_es_poll."""
        if not self.supports_es_polling:
            return False

        if self._soar_client is None:
            return False

        try:
            asset_id = self.get_asset_id()
            asset_data = self._soar_client.get(f"/rest/asset/{asset_id}").json()
            ingest_config = asset_data.get("configuration", {}).get("ingest", {})
            return ingest_config.get("use_es_ingest", False)
        except Exception:
            return False

    def add_result(self, action_result: PhantomActionResult) -> PhantomActionResult:
        """Wrapper for BaseConnector's add_action_result method."""
        return self.add_action_result(action_result)

    def get_results(self) -> list[PhantomActionResult]:
        """Wrapper for BaseConnector's get_action_results method."""
        return self.get_action_results()

    def add_exception(self, exception: Exception) -> None:
        """Public method for adding an exception to an app run result set."""
        # Python name-mangled attribute from BaseConnector; ty can't resolve mangled names
        self._BaseConnector__conn_result.add_exception(  # ty: ignore[unresolved-attribute]
            exception
        )

    def set_csrf_info(self, token: str, referer: str) -> None:
        """Public method for setting the CSRF token in connector."""
        self._set_csrf_info(token, referer)

    def get_app_dir(self) -> str:
        """Override get_app_dir to fix path issue on automation brokers < 7.1.0.

        Returns APP_HOME directly on brokers, which contains the correct SDK app path.
        """
        # If the app dir has been overridden by calling `override_app_dir`, return that
        if self.__app_dir:
            return self.__app_dir.as_posix()

        # Remove when 7.1.0 is the min supported broker version
        remove_when_soar_newer_than("7.1.1")
        # On AB, APP_HOME is set by spawn to the full app path at runtime
        if is_onprem_broker_install():
            return os.getenv("APP_HOME", "")

        # For non-broker just proceed as we did before
        return super().get_app_dir()

    @classmethod
    def get_soar_base_url(cls) -> str:
        """Get the base URL of the Splunk SOAR instance this app is running on."""
        return cls._get_phantom_base_url()

    def override_app_dir(self, app_dir: Path) -> None:
        """Request that the given app_dir be used, instead of whatever super().get_app_dir() returns.

        This is useful for contexts such as Webhooks, where the app dir isn't necessarily the cwd, but we still need to load the app JSON reliably.
        """
        self.__app_dir = app_dir

    def _get_state_file_path(self, asset_id: str) -> Path:
        """Get the state file path for an asset."""
        return Path(self.get_state_dir()) / f"{asset_id}_state.json"

    def load_state_from_file(self, asset_id: str) -> dict:
        """Load state directly from file."""
        state_file = self._get_state_file_path(asset_id)
        if state_file.exists():
            return json.loads(state_file.read_text())
        return {}

    def save_state_to_file(self, asset_id: str, state: dict) -> None:
        """Save state directly to file using atomic write."""
        state_file = self._get_state_file_path(asset_id)
        state_file.parent.mkdir(parents=True, exist_ok=True)

        fd, tmp_path = tempfile.mkstemp(dir=state_file.parent)
        tmp_file = Path(tmp_path)
        try:
            with os.fdopen(fd, "w") as f:
                f.write(json.dumps(state))
            shutil.move(tmp_file, state_file)
        except Exception:
            if tmp_file.exists():
                tmp_file.unlink()
            raise

    def reload_state_from_file(self, asset_id: str) -> dict:
        """Reload state from file and update in-memory state.

        Needed for OAuth flow where one process (webhook) updates the state file and another process (action) needs to see those changes.
        """
        state = self.load_state_from_file(asset_id)
        if state:
            self.save_state(state)
        return state
