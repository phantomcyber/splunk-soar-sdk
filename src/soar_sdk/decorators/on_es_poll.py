__lazy_modules__ = {
    "asyncio",
    "collections.abc",
    "contextlib",
    "copy",
    "functools",
    "inspect",
    "pydantic",
    "soar_sdk.abstract",
    "soar_sdk.action_results",
    "soar_sdk.apis._es_findings",
    "soar_sdk.app",
    "soar_sdk.concurrency",
    "soar_sdk.decorators._es_poll",
    "soar_sdk.decorators._es_poll_preparation",
    "soar_sdk.exceptions",
    "soar_sdk.logging",
    "soar_sdk.meta.actions",
    "soar_sdk.models.finding",
    "soar_sdk.params",
    "soar_sdk.types",
    "typing",
    "uuid",
}

import asyncio
import inspect
import uuid
from collections.abc import Callable
from contextlib import suppress
from copy import deepcopy
from functools import wraps
from typing import TYPE_CHECKING, Any, get_args

from pydantic import SecretStr, ValidationError

from soar_sdk.abstract import SOARClient
from soar_sdk.action_results import ActionResult
from soar_sdk.apis._es_findings import (
    _CONTEXT_MESSAGE,
    _acquire_transport,
    _is_reserved_placeholder,
    _transport_factory_for,
)
from soar_sdk.concurrency import parallel_map
from soar_sdk.decorators._es_poll import _run_direct_es_poll
from soar_sdk.decorators._es_poll_preparation import (
    _FINDING_DEFAULT_FIELDS,
    _add_uploaded_attachment,
    _default_finding_source,
    _finding_default_updates,
)
from soar_sdk.exceptions import (
    ActionFailure,
    FindingAPIError,
    FindingConfigurationError,
)
from soar_sdk.logging import getLogger
from soar_sdk.meta.actions import ActionMeta
from soar_sdk.models.finding import (
    DrilldownDashboard,
    DrilldownSearch,
    Finding,
    FindingEmail,
    FindingEmailAttachment,
)
from soar_sdk.params import OnESPollParams
from soar_sdk.types import Action, action_protocol

if TYPE_CHECKING:
    from soar_sdk.app import App


ESPollingYieldType = Finding
ESPollingSendType = int | None


def _successful_prefix_length(response: dict, batch_size: int) -> int:
    """Return the confirmed successful prefix, or zero for ambiguous outcomes."""
    if not isinstance(response, dict):
        return 0
    created = response.get("created")
    failed = response.get("failed")
    errors = response.get("errors")
    if (
        type(created) is not int
        or type(failed) is not int
        or created < 0
        or failed < 0
        or created + failed != batch_size
        or not isinstance(errors, list)
    ):
        return 0
    indices = []
    for error in errors:
        if not isinstance(error, dict):
            return 0
        index = error.get("index")
        if type(index) is not int or not 0 <= index < batch_size:
            return 0
        indices.append(index)
    if len(set(indices)) != failed or len(indices) != failed:
        return 0
    if failed:
        return min(indices)
    return batch_size if response.get("status") == "success" else 0


def _pre_create_containers(
    batch: list[Finding],
    save_container: Callable[[dict], tuple[bool, str, int | None]],
    logger: Any,  # noqa: ANN401
) -> dict[int, int]:
    """Concurrently pre-create a container for each finding with attachments.

    Returns a mapping of batch index to container ID for findings whose
    container was created successfully. Findings without attachments and
    findings whose container creation fails are omitted.
    """
    indices = [idx for idx, item in enumerate(batch) if item.attachments]

    def create(idx: int) -> tuple[int, int | None]:
        item = batch[idx]
        try:
            container_data = {
                "name": item.rule_title,
                "source_data_identifier": str(uuid.uuid4()),
            }
            ret_val, message, container_id = save_container(container_data)
            if not ret_val or not container_id:
                logger.warning(
                    "save_container failed for '%s': %s", item.rule_title, message
                )
                return idx, None
            return idx, container_id
        except Exception as e:
            logger.warning(
                f"Failed to pre-create container for finding '{item.rule_title}': {e}"
            )
            return idx, None

    results = parallel_map(create, indices)
    return {idx: cid for idx, cid in results if cid is not None}


def _upload_all_attachments(
    batch: list[Finding],
    containers: dict[int, int],
    base_url: str,
    soar: SOARClient,
    logger: Any,  # noqa: ANN401
) -> tuple[int, int]:
    """Concurrently upload every attachment across the whole batch in one wave.

    Builds a single flat list of (finding index, attachment) work items across
    all findings that have a container, then uploads them all through one
    thread pool so uploads for different findings run in parallel. Results are
    reassembled per finding in the original attachment order, populating each
    finding's email with the resulting vault links.

    Returns a tuple of (total files uploaded, findings that received files).
    """
    work: list[tuple[int, Any]] = [
        (idx, attachment)
        for idx, item in enumerate(batch)
        if idx in containers
        for attachment in (item.attachments or [])
    ]

    def upload(job: tuple[int, Any]) -> tuple[int, Any, str | None]:
        idx, attachment = job
        try:
            vault_id = soar.vault.create_attachment(
                containers[idx], attachment.data, attachment.file_name
            )
            return idx, attachment, vault_id
        except Exception as e:
            logger.warning(
                f"Failed to add {attachment.file_name} to container vault: {e}"
            )
            return idx, attachment, None

    results = parallel_map(upload, work)

    per_finding: dict[int, list[tuple[Any, str]]] = {}
    for idx, attachment, vault_id in results:
        if vault_id is None:
            continue
        vault_link = f"{base_url}/rest/download_attachment?vault_id={vault_id}"
        per_finding.setdefault(idx, []).append((attachment, vault_link))

    total_uploaded = 0
    findings_with_files = 0
    for idx, uploads in per_finding.items():
        item = batch[idx]
        email_metadata: dict[str, Any] = {}
        for attachment, vault_link in uploads:
            _add_uploaded_attachment(
                email_metadata, attachment, vault_link, len(attachment.data)
            )
        email_attachments = [
            FindingEmailAttachment(**metadata)
            for metadata in email_metadata["attachments"]
        ]

        if item.email is None:
            item.email = FindingEmail()
        item.email.attachments = email_attachments
        if raw_email_link := email_metadata.get("raw_email_link"):
            item.email.raw_email_link = raw_email_link

        total_uploaded += len(email_attachments)
        findings_with_files += 1

    return total_uploaded, findings_with_files


class OnESPollDecorator:
    """Class-based decorator for tagging a function as the special 'on es poll' action."""

    def __init__(self, app: "App") -> None:
        self.app = app

    def __call__(self, function: Callable) -> Action:
        """Decorator for the 'on es poll' action. The decorated function must be a Generator or AsyncGenerator. Only one on_es_poll action is allowed per app.

        Usage:
        The generator should yield a `Finding`. Upon receiving an event from the generator, the SDK will submit the Finding to Splunk Enterprise Security and create a linked SOAR Container.
        The generator should accept a "send type" of `int | None`. When a Finding is successfully delivered to ES and linked to a Container, the SDK will send the Container ID back into the generator. The Container is useful for storing large attachments included with the Finding.
        Record resumable ingest state immediately before each yield, without
        advancing past unyielded findings. After an unconfirmed write, the SDK
        checkpoints only the confirmed prefix and stops polling. Findings from
        that point onward may be delivered again. State written after a yield
        may be retried conservatively. Classic SOAR polling reports a failed
        action for an incomplete batch.

        With bundle-provided ES execution context, findings are created directly
        without SOAR containers. The generator receives None; ordered creation
        outcomes are returned in action-result data, with a partial summary for
        mixed outcomes. Local attachments are uploaded before finding creation;
        successful finding/file pairs are then queued for association.
        Set a stable `source_record_id` to reuse a finding's direct ES
        idempotency key when it is delivered again.
        Connectors must handle source read/parse errors before yielding separately.
        """
        if self.app.actions_manager.get_action("on_es_poll"):
            raise TypeError(
                "The 'on_es_poll' decorator can only be used once per App instance."
            )

        is_generator = inspect.isgeneratorfunction(function)
        is_async_generator = inspect.isasyncgenfunction(function)

        generator_type = inspect.signature(function).return_annotation
        generator_type_args = get_args(generator_type)

        if not (is_generator or is_async_generator) or len(generator_type_args) < 2:
            raise TypeError(
                "The on_es_poll function must be a Generator or AsyncGenerator (use 'yield')."
            )

        yield_type = generator_type_args[0]
        send_type = generator_type_args[1]

        if yield_type != ESPollingYieldType:
            raise TypeError(
                f"@on_es_poll generator should have yield type {ESPollingYieldType}."
            )
        if send_type != ESPollingSendType:
            raise TypeError(
                f"@on_es_poll generator should have send type {ESPollingSendType}."
            )

        action_identifier = "on_es_poll"
        action_name = "on es poll"

        validated_params_class = OnESPollParams
        logger = getLogger()

        @action_protocol
        @wraps(function)
        def inner(
            params: OnESPollParams,
            soar: SOARClient = self.app.soar_client,
            *args: Any,  # noqa: ANN401
            **kwargs: Any,  # noqa: ANN401
        ) -> bool:
            try:
                action_params = validated_params_class.model_validate(params)
            except ValidationError as e:
                logger.info(f"Parameter validation error: {e!s}")
                return self.app._adapt_action_result(
                    ActionResult(status=False, message=f"Invalid parameters: {e!s}"),
                    self.app.actions_manager,
                )

            recorded = self.app._es_context_error
            gateway = False
            try:
                if recorded is not None:
                    # handle() already saw the context fail; resolve nothing again,
                    # so a later lookup can never fall through to classic polling.
                    raise recorded
                es_context = soar._get_es_finding_context()
                if es_context is not None:
                    factory = _transport_factory_for(es_context)
                    probe = _acquire_transport(factory) if factory else None
                    if probe is not None:
                        gateway = True
                        with suppress(Exception):
                            probe.close()
                    elif _is_reserved_placeholder(es_context[1]):
                        raise FindingConfigurationError(_CONTEXT_MESSAGE)
            except FindingAPIError as error:
                return self.app._adapt_action_result(
                    ActionResult(status=False, message=error.message),
                    self.app.actions_manager,
                )
            kwargs = self.app._build_magic_args(function, soar=soar, **kwargs)
            generator = function(action_params, *args, **kwargs)

            if es_context is not None:
                action_params._base_url = es_context[0]
                token = es_context[1]
                # In gateway mode the sandbox holds no usable ES credential.
                action_params._access_token = (
                    None
                    if gateway
                    else token
                    if isinstance(token, SecretStr)
                    else SecretStr(token)
                )
                try:
                    return _run_direct_es_poll(
                        self.app,
                        generator,
                        action_params,
                        soar,
                        is_async=is_async_generator,
                    )
                finally:
                    action_params._base_url = None
                    action_params._access_token = None

            asset_id = self.app.actions_manager.get_asset_id()
            asset_data = soar.get(f"/rest/asset/{asset_id}").json()
            ingest_config = asset_data.get("configuration", {}).get("ingest", {})

            es_security_domain = ingest_config.get("es_security_domain")
            app_name = str(self.app.app_meta_info.get("name", ""))
            asset_name: str = asset_data.get("name", "")
            finding_source = _default_finding_source(app_name, asset_name)

            if not es_security_domain:
                return self.app._adapt_action_result(
                    ActionResult(
                        status=False,
                        message="ES ingest requires 'es_security_domain' to be configured in asset ingest settings",
                    ),
                    self.app.actions_manager,
                )

            drilldown_searches: list[DrilldownSearch] | None = None
            drilldown_dashboards: list[DrilldownDashboard] | None = None
            raw_drilldown_searches = ingest_config.get("es_drilldown_searches")
            raw_drilldown_dashboards = ingest_config.get("es_drilldown_dashboards")
            if raw_drilldown_searches:
                try:
                    drilldown_searches = [
                        DrilldownSearch(**s) for s in raw_drilldown_searches
                    ]
                except (TypeError, ValidationError) as e:
                    return self.app._adapt_action_result(
                        ActionResult(
                            status=False,
                            message=f"Failed to parse es_drilldown_searches: {e}",
                        ),
                        self.app.actions_manager,
                    )
            if raw_drilldown_dashboards:
                try:
                    drilldown_dashboards = [
                        DrilldownDashboard(**d) for d in raw_drilldown_dashboards
                    ]
                except (TypeError, ValidationError) as e:
                    return self.app._adapt_action_result(
                        ActionResult(
                            status=False,
                            message=f"Failed to parse es_drilldown_dashboards: {e}",
                        ),
                        self.app.actions_manager,
                    )

            # Keep classic validation and empty-value handling while sharing
            # the finding/default precedence rules with direct polling.
            prepared_ingest = {
                **ingest_config,
                "es_urgency": ingest_config.get("es_urgency") or None,
                "es_investigation_type": ingest_config.get("es_investigation_type")
                or None,
                "es_drilldown_searches": drilldown_searches,
                "es_drilldown_dashboards": drilldown_dashboards,
            }

            if is_async_generator:

                def polling_step(
                    last_container_id: ESPollingSendType,
                ) -> ESPollingYieldType:
                    return asyncio.run(generator.asend(last_container_id))
            else:

                def polling_step(
                    last_container_id: ESPollingSendType,
                ) -> ESPollingYieldType:
                    return generator.send(last_container_id)

            last_container_id = None
            findings_created = 0
            max_findings = action_params.container_count or None
            batch_size = soar.MAX_BULK_FINDINGS
            generator_exhausted = False
            ingest_state = self.app.asset._ingest_state
            try:
                system_info = soar.get("/rest/system_info").json()
                base_url = system_info.get("base_url", "").rstrip("/")
            except Exception:
                base_url = ""
            if not base_url:
                base_url = self.app.actions_manager.get_soar_base_url().rstrip("/")

            def _apply_defaults(item: Finding) -> None:
                current = {
                    field: getattr(item, field) for field in _FINDING_DEFAULT_FIELDS
                }
                for field, value in _finding_default_updates(
                    current, prepared_ingest, finding_source
                ).items():
                    setattr(item, field, value)

            def close_failed_poll() -> None:
                try:
                    if is_async_generator:
                        asyncio.run(generator.aclose())
                    else:
                        generator.close()
                except Exception:
                    logger.warning(
                        "Could not close the ES poll generator after a failed batch."
                    )

            while not generator_exhausted:
                batch: list[Finding] = []
                remaining = batch_size
                if max_findings is not None:
                    remaining = min(remaining, max_findings - findings_created)

                if ingest_state is not None:
                    ingest_state.begin_transaction()
                checkpoints = []

                while len(batch) < remaining:
                    try:
                        send_value = last_container_id if not batch else None
                        item = polling_step(send_value)
                    except (StopIteration, StopAsyncIteration):
                        generator_exhausted = True
                        break
                    except ActionFailure as e:
                        e.set_action_name(action_name)
                        if ingest_state is not None and ingest_state.in_transaction:
                            ingest_state.rollback()
                        return self.app._adapt_action_result(
                            ActionResult(status=False, message=str(e)),
                            self.app.actions_manager,
                        )
                    except Exception as e:
                        self.app.actions_manager.add_exception(e)
                        logger.error(f"Error during finding processing: {e!s}")
                        if ingest_state is not None and ingest_state.in_transaction:
                            ingest_state.rollback()
                        return self.app._adapt_action_result(
                            ActionResult(status=False, message=str(e)),
                            self.app.actions_manager,
                        )

                    if type(item) is not ESPollingYieldType:
                        logger.warning(
                            f"Expected {ESPollingYieldType}, got {type(item)}, skipping"
                        )
                        continue

                    _apply_defaults(item)
                    batch.append(item)
                    if ingest_state is not None:
                        checkpoints.append(deepcopy(ingest_state.get_all()))

                if not batch:
                    if ingest_state is not None and ingest_state.in_transaction:
                        ingest_state.commit()
                    break

                pre_created_containers = _pre_create_containers(
                    batch, self.app.actions_manager.save_container, logger
                )
                total_vault_atts, containers_with_atts = _upload_all_attachments(
                    batch, pre_created_containers, base_url, soar, logger
                )

                if total_vault_atts:
                    self.app.actions_manager.save_progress(
                        f"Added {total_vault_atts} file(s) to "
                        f"{containers_with_atts} container(s)"
                    )

                findings_payload = [item.to_dict() for item in batch]

                batch_container_ids: list[int | None] | None = None
                if pre_created_containers:
                    batch_container_ids = [
                        pre_created_containers.get(idx) for idx in range(len(batch))
                    ]

                self.app.actions_manager.save_progress(
                    f"Creating {len(batch)} finding(s) in bulk"
                )
                try:
                    bulk_response = soar.create_findings_bulk(
                        findings_payload, container_ids=batch_container_ids
                    )
                except Exception as e:
                    logger.error(f"Failed to bulk create findings: {e}")
                    close_failed_poll()
                    if ingest_state is not None and ingest_state.in_transaction:
                        ingest_state.rollback()
                    for cid in pre_created_containers.values():
                        try:
                            soar.container.delete(cid)
                        except Exception as del_err:
                            logger.warning(
                                f"Failed to clean up container {cid}: {del_err}"
                            )
                    msg = (
                        f"Failed to bulk create findings: {e}. "
                        f"{findings_created} finding(s) created before failure. "
                        f"The failed batch ({len(batch)} finding(s)) will be retried on the next poll."
                    )
                    return self.app._adapt_action_result(
                        ActionResult(status=False, message=msg),
                        self.app.actions_manager,
                    )

                prefix_length = _successful_prefix_length(bulk_response, len(batch))
                if prefix_length < len(batch):
                    close_failed_poll()
                    if ingest_state is not None:
                        if prefix_length:
                            ingest_state.put_all(checkpoints[prefix_length - 1])
                            ingest_state.commit()
                        else:
                            ingest_state.rollback()
                    # A partial response may include successful findings linked to
                    # these containers. Preserve them rather than running the
                    # exception cleanup for the entire batch.
                    msg = (
                        "Bulk finding creation was incomplete. "
                        f"Preserved the successful prefix ({prefix_length} finding(s)); "
                        "polling stopped so the remaining findings can be retried."
                    )
                    return self.app._adapt_action_result(
                        ActionResult(status=False, message=msg),
                        self.app.actions_manager,
                    )

                if ingest_state is not None and ingest_state.in_transaction:
                    ingest_state.commit()

                created = bulk_response.get("created", 0)
                failed = bulk_response.get("failed", 0)
                self.app.actions_manager.save_progress(
                    f"Created {created} finding(s), {failed} failed"
                )

                findings_created += created

                response_container_ids: list[int | None] = bulk_response.get(
                    "container_ids", []
                )
                if response_container_ids:
                    last_container_id = response_container_ids[-1]

                if max_findings is not None and findings_created >= max_findings:
                    break

            self.app.actions_manager.save_progress(
                f"Successfully added findings: {findings_created},"
            )

            return self.app._adapt_action_result(
                ActionResult(
                    status=True,
                    message=f"Finding processing complete. Created {findings_created} findings.",
                ),
                self.app.actions_manager,
            )

        inner.params_class = validated_params_class

        class OnESPollActionMeta(ActionMeta):
            def model_dump(self, *args: object, **kwargs: object) -> dict[str, Any]:
                data = super().model_dump(*args, **kwargs)
                data["output"] = []
                return data

        inner.meta = OnESPollActionMeta(
            action=action_name,
            identifier=action_identifier,
            description=inspect.getdoc(function) or action_name,
            verbose="Callback action for the on_es_poll ingest functionality",
            type="ingest",
            read_only=True,
            parameters=validated_params_class,
            versions="EQ(*)",
        )

        self.app.actions_manager.set_action(action_identifier, inner)
        self.app.actions_manager.supports_es_polling = True
        self.app._dev_skip_in_pytest(function, inner)
        return inner
