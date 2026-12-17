__lazy_modules__ = {
    "collections.abc",
    "functools",
    "inspect",
    "soar_sdk.abstract",
    "soar_sdk.action_results",
    "soar_sdk.app",
    "soar_sdk.async_utils",
    "soar_sdk.exceptions",
    "soar_sdk.logging",
    "soar_sdk.meta.actions",
    "soar_sdk.models.container",
    "soar_sdk.params",
    "soar_sdk.types",
    "typing",
}

import inspect
from collections.abc import Callable, Iterator
from functools import wraps
from typing import TYPE_CHECKING, Any

from soar_sdk.abstract import SOARClient
from soar_sdk.action_results import ActionResult
from soar_sdk.async_utils import run_async_if_needed
from soar_sdk.exceptions import ActionFailure
from soar_sdk.logging import getLogger
from soar_sdk.meta.actions import ActionMeta
from soar_sdk.params import OnPollParams
from soar_sdk.types import Action, action_protocol

if TYPE_CHECKING:
    from soar_sdk.app import App
    from soar_sdk.models.container import OnPollArtifactPolicy


def _save_artifact_batch(
    artifacts: list[dict],
    save_artifacts: Callable,
) -> None:
    save_result = save_artifacts(artifacts)
    if save_result is not None and not save_result[0]:
        raise ActionFailure(f"Failed to save artifacts: {save_result[1]}")


def _save_complete_artifact_batch(
    artifacts: list[dict],
    policy: "OnPollArtifactPolicy",
    save_artifacts: Callable,
) -> None:
    # An explicitly suppressed artifact can still be saved before the trigger.
    trigger = (
        next(
            (
                i
                for i in range(len(artifacts) - 1, -1, -1)
                if artifacts[i].get("run_automation") is not False
            ),
            None,
        )
        if policy.run_automation
        else None
    )

    preceding = [
        {**artifact, "run_automation": False}
        for i, artifact in enumerate(artifacts)
        if i != trigger
    ]
    # Phantom can partially accept a bulk write. Wait for that response before
    # sending the artifact that starts automation.
    if preceding:
        _save_artifact_batch(preceding, save_artifacts)
    if trigger is not None:
        _save_artifact_batch(
            [{**artifacts[trigger], "run_automation": True}], save_artifacts
        )


def _flush_artifact_buffer(
    artifact_buffer: list[dict],
    save_artifacts: Callable,
    logger: Any,  # noqa: ANN401
    policy: "OnPollArtifactPolicy | None" = None,
) -> None:
    if policy is not None and len(artifact_buffer) != policy.expected_count:
        logger.warning(
            "Skipping incomplete artifact batch (expected %d, received %d)",
            policy.expected_count,
            len(artifact_buffer),
        )
        artifact_buffer.clear()
        return
    if not artifact_buffer:
        return
    if policy is None:
        if "run_automation" not in artifact_buffer[-1]:
            artifact_buffer[-1]["run_automation"] = True
        _save_artifact_batch(artifact_buffer.copy(), save_artifacts)
    else:
        _save_complete_artifact_batch(artifact_buffer, policy, save_artifacts)
    for a in artifact_buffer:
        logger.info(f"Added artifact: {a.get('name', 'Unnamed artifact')}")
    artifact_buffer.clear()


class OnPollDecorator:
    """Class-based decorator for tagging a function as the special 'on poll' action."""

    def __init__(self, app: "App") -> None:
        self.app = app

    def __call__(self, function: Callable) -> Action:
        """Decorator for the 'on poll' action.

        The decorated function must be a generator (using yield) or return an Iterator that yields Container and/or Artifact objects. Only one on_poll action is allowed per app.

        Usage:
        If a Container is yielded first, all subsequent Artifacts will be added to that container unless they already have a `container_id`.
        If an `Artifact` is yielded without a container and no `container_id` is set, it will be skipped.
        """
        if self.app.actions_manager.get_action("on_poll"):
            raise TypeError(
                "The 'on_poll' decorator can only be used once per App instance."
            )

        # Check if function is generator function or has a return type annotation of iterator
        is_generator = inspect.isgeneratorfunction(function)
        is_async_generator = inspect.isasyncgenfunction(function)
        signature = inspect.signature(function)
        has_iterator_return = False

        # Check if the return annotation is an Iterator type
        if (
            signature.return_annotation != inspect.Signature.empty
            and hasattr(signature.return_annotation, "__origin__")
            and signature.return_annotation.__origin__ is Iterator
        ):
            has_iterator_return = True

        if not (is_generator or is_async_generator or has_iterator_return):
            raise TypeError(
                "The on_poll function must be a generator (use 'yield') or return an Iterator."
            )

        action_identifier = "on_poll"
        action_name = "on poll"

        # Use OnPollParams for on_poll actions
        validated_params_class = OnPollParams
        logger = getLogger()

        @action_protocol
        @wraps(function)
        def inner(
            params: OnPollParams,
            soar: SOARClient = self.app.soar_client,
            *args: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> bool:
            # Lazy imports to avoid circular dependencies
            from soar_sdk.models.artifact import Artifact
            from soar_sdk.models.container import Container

            ingest_state = None
            owns_state_transaction = False
            try:
                # Validate poll params
                try:
                    action_params = validated_params_class.model_validate(params)
                except Exception as e:
                    logger.info(f"Parameter validation error: {e!s}")
                    return self.app._adapt_action_result(
                        ActionResult(
                            status=False, message=f"Invalid parameters: {e!s}"
                        ),
                        self.app.actions_manager,
                    )

                kwargs = self.app._build_magic_args(function, soar=soar, **kwargs)

                ingest_state = self.app.asset.ingest_state
                if not ingest_state.in_transaction:
                    ingest_state.begin_transaction()
                    owns_state_transaction = True

                result = function(action_params, *args, **kwargs)
                result = run_async_if_needed(result)

                # Check if container_id is provided in params
                container_id = getattr(params, "container_id", None)
                container_created = False

                # Buffer artifacts per container so we can set run_automation=True
                # on the last one before flushing to SOAR.
                artifact_buffer: list[dict] = []
                artifact_policy = None

                for item in result:
                    # Check if the item is a Container
                    if isinstance(item, Container):
                        _flush_artifact_buffer(
                            artifact_buffer,
                            self.app.actions_manager.save_artifacts,
                            logger,
                            artifact_policy,
                        )

                        # TODO: Change save_container for incorporation with container.create()
                        container = item.to_dict()  # Convert for saving
                        artifact_policy = item.on_poll_artifact_policy
                        if artifact_policy is not None:
                            container["run_automation"] = False
                        ret_val, message, cid = self.app.actions_manager.save_container(
                            container
                        )
                        logger.info(f"Creating container: {container['name']}")

                        is_duplicate = "duplicate container found" in message.lower()
                        if not ret_val and not is_duplicate:
                            raise ActionFailure(
                                f"Failed to create container: {message}"
                            )

                        if ret_val or is_duplicate:
                            if cid is None:
                                raise ActionFailure(
                                    "Failed to reuse duplicate container: no container ID was returned"
                                )
                            container_id = cid
                            container_created = True
                            item.container_id = container_id

                        # Covered by test_on_poll::test_on_poll_yields_container_duplicate, but branch coverage detection on generator functions is wonky
                        if is_duplicate:  # pragma: no cover
                            logger.info(
                                "Duplicate container found, reusing existing container"
                            )

                        continue

                    # Check for Artifact
                    if not isinstance(item, Artifact):
                        logger.info(
                            f"Warning: Item is not a Container or Artifact, skipping: {item}"
                        )
                        continue

                    artifact_dict = item.to_dict()  # Convert for saving

                    if (
                        not container_id
                        and not container_created
                        and "container_id" not in artifact_dict
                    ):
                        # No container for this artifact
                        logger.info(
                            f"Warning: Artifact has no container, skipping: {item}"
                        )
                        continue

                    if container_id and "container_id" not in artifact_dict:
                        # Set the container_id
                        artifact_dict["container_id"] = container_id
                        item.container_id = container_id

                    artifact_buffer.append(artifact_dict)

                _flush_artifact_buffer(
                    artifact_buffer,
                    self.app.actions_manager.save_artifacts,
                    logger,
                    artifact_policy,
                )

                if owns_state_transaction:
                    ingest_state.commit()
                    owns_state_transaction = False

                return self.app._adapt_action_result(
                    ActionResult(status=True, message="Polling complete"),
                    self.app.actions_manager,
                )
            except ActionFailure as e:
                if (
                    owns_state_transaction
                    and ingest_state is not None
                    and ingest_state.in_transaction
                ):
                    ingest_state.rollback()
                e.set_action_name(action_name)
                return self.app._adapt_action_result(
                    ActionResult(
                        status=False,
                        message=str(e),
                        param=action_params._to_action_result_params(),
                    ),
                    self.app.actions_manager,
                )
            except Exception as e:
                if (
                    owns_state_transaction
                    and ingest_state is not None
                    and ingest_state.in_transaction
                ):
                    ingest_state.rollback()
                self.app.actions_manager.add_exception(e)
                logger.info(f"Error during polling: {e!s}")
                return self.app._adapt_action_result(
                    ActionResult(status=False, message=str(e)),
                    self.app.actions_manager,
                )

        inner.params_class = validated_params_class

        # Custom ActionMeta class for on_poll (has no output)
        class OnPollActionMeta(ActionMeta):
            def model_dump(self, *args: object, **kwargs: object) -> dict[str, Any]:
                data = super().model_dump(*args, **kwargs)
                # Poll actions have no output
                data["output"] = []
                return data

        inner.meta = OnPollActionMeta(
            action=action_name,
            identifier=action_identifier,
            description=inspect.getdoc(function) or action_name,
            verbose="Callback action for the on_poll ingest functionality",
            type="ingest",
            read_only=True,
            parameters=validated_params_class,
            versions="EQ(*)",
        )

        self.app.actions_manager.set_action(action_identifier, inner)
        self.app._dev_skip_in_pytest(function, inner)
        return inner
