"""Direct ES polling, independent of classic SOAR container and vault APIs."""

__lazy_modules__ = {
    "asyncio",
    "contextlib",
    "copy",
    "httpx2",
    "json",
    "sys",
    "soar_sdk.abstract",
    "soar_sdk.action_results",
    "soar_sdk.apis._es_findings",
    "soar_sdk.app",
    "soar_sdk.asset_state",
    "soar_sdk.exceptions",
    "soar_sdk.decorators._es_poll_attachments",
    "soar_sdk.decorators._es_poll_preparation",
    "soar_sdk.models.finding",
    "soar_sdk.logging",
    "soar_sdk.params",
    "time",
    "typing",
    "uuid",
}

import asyncio
import json
import sys
from contextlib import suppress
from copy import deepcopy
from time import sleep
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import httpx2

from soar_sdk.abstract import SOARClient
from soar_sdk.action_results import ActionResult
from soar_sdk.apis._es_findings import _RuntimeTransportError
from soar_sdk.decorators._es_poll_attachments import (
    _queue_poll_attachment_links,
    _upload_poll_attachments,
)
from soar_sdk.decorators._es_poll_preparation import (
    _default_finding_source,
    _finding_default_updates,
)
from soar_sdk.exceptions import ActionFailure, FindingAPIError
from soar_sdk.logging import getLogger
from soar_sdk.models.finding import Finding
from soar_sdk.params import OnESPollParams

if TYPE_CHECKING:
    from soar_sdk.app import App
    from soar_sdk.asset_state import AssetStateType


_RECORD_REJECTION_STATUSES = {400, 413, 422}


def _is_record_rejection(outcome: dict[str, Any]) -> bool:
    status = outcome.get("status_code")
    return outcome.get("error_code") == "validation" and (
        status is None or (type(status) is int and status in _RECORD_REJECTION_STATUSES)
    )


def _poll_error_details(stage: str, error: Exception) -> dict[str, str | int]:
    """Describe a polling failure without exception text or dynamic class names."""
    error_type = next(
        kind.__name__
        for kind in (
            httpx2.HTTPStatusError,
            httpx2.TimeoutException,
            httpx2.TransportError,
            FindingAPIError,
            ActionFailure,
            TimeoutError,
            ConnectionError,
            KeyError,
            TypeError,
            ValueError,
            RuntimeError,
            OSError,
            Exception,
        )
        if isinstance(error, kind)
    )
    details: dict[str, str | int] = {"stage": stage, "error_type": error_type}
    # Connectors may identify a failure before yielding their first finding.
    # Accept fixed codes only; never copy their exception text or class name.
    with suppress(Exception):
        code = getattr(error, "polling_error_code", None)
        if type(code) is str and code in {"authentication", "mailbox"}:
            details["reason"] = code
    with suppress(Exception):
        status = getattr(error, "status_code", None)
        if status is None:
            status = getattr(getattr(error, "response", None), "status_code", None)
        if type(status) is int and 100 <= status <= 599:
            details["status_code"] = status
    # LB state storage uses gRPC, but classic SOAR does not require grpcio.
    # Read only a recognized status enum, never details(), debug strings or args.
    grpc = sys.modules.get("grpc")
    if grpc is not None and isinstance(error, getattr(grpc, "RpcError", ())):
        details["error_type"] = "RpcError"
        with suppress(Exception):
            code = error.code().name
            if code in {
                "CANCELLED",
                "UNKNOWN",
                "INVALID_ARGUMENT",
                "DEADLINE_EXCEEDED",
                "NOT_FOUND",
                "ALREADY_EXISTS",
                "PERMISSION_DENIED",
                "RESOURCE_EXHAUSTED",
                "FAILED_PRECONDITION",
                "ABORTED",
                "OUT_OF_RANGE",
                "UNIMPLEMENTED",
                "INTERNAL",
                "UNAVAILABLE",
                "DATA_LOSS",
                "UNAUTHENTICATED",
            }:
                details["rpc_code"] = code
    return details


def _create_poll_findings(
    soar: SOARClient,
    payloads: list[dict[str, Any]],
    idempotency_keys: list[UUID],
) -> list[dict[str, Any]]:
    """Retry failed creates in memory without reserving or uploading files again.

    Reuse each finding's idempotency key on every attempt.
    """

    def create(indexes: list[int]) -> list[dict[str, Any]]:
        rows = soar.create_findings_bulk(
            [payloads[index] for index in indexes],
            idempotency_keys=[idempotency_keys[index] for index in indexes],
        )["results"]
        if len(rows) != len(indexes) or any(
            type(row["index"]) is not int
            or row["index"] != index
            or type(row["success"]) is not bool
            for index, row in enumerate(rows)
        ):
            raise FindingAPIError("Unconfirmed ES finding outcomes.")
        return rows

    # Gateway 502/504 rows are unknown outcomes (the write may have run). They are
    # kept for final reporting only; retry eligibility follows the latest attempt.
    unknown: dict[int, dict[str, Any]] = {}

    def remember(row: dict[str, Any]) -> None:
        if row.get("error_code") == "timeout" and row.get("status_code") in {502, 504}:
            unknown[row["index"]] = row

    results = create(list(range(len(payloads))))
    for row in results:
        if not row["success"]:
            remember(row)
    for delay in (1, 2):
        pending = [
            index
            for index, result in enumerate(results)
            if not result["success"]
            and result.get("error_code") in {"rate_limit", "unavailable", "timeout"}
        ]
        if not pending:
            break
        sleep(delay)
        try:
            retried = create(pending)
        except _RuntimeTransportError:
            # Transport setup failed before any retry POST: keep the earlier rows
            # so successful creates are still linked and checkpointed.
            break
        for result in retried:
            index = pending[result["index"]]
            row = {**result, "index": index}
            results[index] = row
            if row["success"]:
                unknown.pop(index, None)
            else:
                remember(row)
    # A later success removed its entry, so everything left ended unsuccessful.
    for index, row in unknown.items():
        results[index] = row
    return results


def _run_direct_es_poll(
    app: "App",
    generator: Any,  # noqa: ANN401
    params: OnESPollParams,
    soar: SOARClient,
    *,
    is_async: bool,
) -> bool:
    """Consume findings, report each outcome, and never create SOAR containers."""
    results: list[dict[str, Any]] = []
    batch: list[tuple[int, Any, AssetStateType | None]] = []
    ingest = app._es_ingest_config
    state = app.asset._ingest_state
    polling_failed = False
    checkpoint_blocked = False
    retry_checkpoint: AssetStateType | None = None
    polling_errors: list[dict[str, str | int]] = []
    stage = "state_begin"
    count = 0
    used_attachment_ids: set[str] = set()
    attachment_count = 0
    finding_source = _default_finding_source(
        str(app.app_meta_info.get("name", "")), app._asset_name
    )

    def record_error(error_stage: str, error: Exception) -> None:
        details = _poll_error_details(error_stage, error)
        polling_errors.append(details)
        getLogger().error(
            "ES polling failure: stage=%s error_type=%s status_code=%s rpc_code=%s reason=%s "
            "findings_accepted=%s findings_recorded=%s pending_findings=%s",
            details["stage"],
            details["error_type"],
            details.get("status_code"),
            details.get("rpc_code"),
            details.get("reason"),
            count,
            len(results),
            len(batch),
        )

    def flush() -> bool:
        nonlocal attachment_count, checkpoint_blocked, retry_checkpoint, stage
        if not batch:
            return True
        stage = "prepare_findings"
        start = len(results)
        payloads = []
        indexes = []
        findings = []
        for index, item, _ in batch:
            message = None
            payload = None
            if not isinstance(item, Finding):
                message = "ES polling must yield Finding objects."
            else:
                with suppress(ValueError):
                    payload = item.to_dict()
            if payload is None:
                results.append(
                    {
                        "index": index,
                        "success": False,
                        "error_code": "validation",
                        "message": message or "Invalid ES finding payload.",
                    }
                )
                continue
            payload.update(_finding_default_updates(payload, ingest, finding_source))
            payloads.append(payload)
            indexes.append(index)
            findings.append(item)
        if payloads:
            stage = "upload_attachments"
            attachments = _upload_poll_attachments(
                soar, findings, payloads, params.base_url or "", used_attachment_ids
            )
            stage = "create_findings"
            keys = [
                uuid5(
                    NAMESPACE_URL,
                    json.dumps(
                        [
                            "splunk-soar-es-finding",
                            str(soar.get_asset_id()),
                            item.source_record_id,
                        ],
                        ensure_ascii=True,
                    ),
                )
                if item.source_record_id is not None
                else uuid4()
                for item in findings
            ]
            response = _create_poll_findings(soar, payloads, keys)
            stage = "process_response"
            batch_results = []
            for result in response:
                position = result["index"]
                entry = {**result, "index": indexes[position]}
                if attachments[position]:
                    entry["attachments"] = attachments[position]
                batch_results.append(entry)
            stage = "associate_attachments"
            _queue_poll_attachment_links(soar, batch_results)
            results.extend(batch_results)
        first_failure = None
        for outcome in results[start:]:
            if not outcome["success"]:
                index = outcome["index"]
                if _is_record_rejection(outcome):
                    outcome["disposition"] = "rejected"
                else:
                    first_failure = (
                        index if first_failure is None else min(first_failure, index)
                    )
                getLogger().warning(
                    "ES polling %s finding at index %s "
                    "(error_code=%s, status_code=%s, transport_reason=%s)",
                    "rejected" if "disposition" in outcome else "could not confirm",
                    index,
                    outcome.get("error_code"),
                    outcome.get("status_code"),
                    outcome.get("transport_reason"),
                )

        if first_failure is not None:
            checkpoint_blocked = True
            if prefix := first_failure - batch[0][0]:
                retry_checkpoint = batch[prefix - 1][2]
        elif state is not None:
            stage = "state_commit"
            state.commit()
            stage = "state_begin"
            state.begin_transaction()
        batch.clear()
        attachment_count = 0
        return not checkpoint_blocked

    try:
        if state is not None:
            state.begin_transaction()
        while not params.container_count or count < params.container_count:
            try:
                stage = "poll"
                item = (
                    asyncio.run(generator.asend(None))
                    if is_async
                    else generator.send(None)
                )
            except (StopIteration, StopAsyncIteration):
                break
            stage = "read_finding"
            file_count = len(item.attachments or []) if isinstance(item, Finding) else 0
            stage = "state_read"
            checkpoint = deepcopy(state.get_all()) if state is not None else None
            if batch and attachment_count + file_count > 20:
                # Exclude the lookahead from the previous batch's checkpoint.
                previous = batch[-1][2]
                if state is not None and previous is not None:
                    stage = "state_restore"
                    state.put_all(previous)
                if not flush():
                    break
                if state is not None and checkpoint is not None:
                    stage = "state_restore"
                    state.put_all(checkpoint)
            batch.append((count, item, checkpoint))
            attachment_count += file_count
            count += 1
            if len(batch) == soar.MAX_BULK_FINDINGS and not flush():
                break
        if not checkpoint_blocked:
            flush()
    except Exception as error:
        # Handler exceptions can contain credentials or message contents.
        polling_failed = True
        record_error(stage, error)
    except BaseException:
        # A runtime deadline may interrupt a batch before every request starts.
        # Keep the previous checkpoint and let the runtime report the timeout.
        polling_failed = True
        raise
    finally:
        try:
            if is_async:
                asyncio.run(generator.aclose())
            else:
                generator.close()
        except Exception as error:
            polling_failed = True
            record_error("generator_close", error)
        if state is not None and state.in_transaction:
            try:
                if polling_failed or (checkpoint_blocked and retry_checkpoint is None):
                    stage = "state_rollback"
                    state.rollback()
                else:
                    if retry_checkpoint is not None:
                        stage = "state_restore"
                        state.put_all(retry_checkpoint)
                    stage = "state_commit"
                    state.commit()
            except Exception as error:
                polling_failed = True
                record_error(stage, error)
                try:
                    state.rollback()
                except Exception as rollback_error:
                    record_error("state_rollback", rollback_error)

    results.sort(key=lambda result: result["index"])
    created = sum(result["success"] for result in results)
    failed = len(results) - created
    attachments = [item for result in results for item in result.get("attachments", [])]
    uploaded = sum(item["success"] for item in attachments)
    upload_failed = len(attachments) - uploaded
    links = [
        result["attachment_links"] for result in results if "attachment_links" in result
    ]
    links_queued = sum(
        len(link["attachment_ids"]) for link in links if link["status"] == "queued"
    )
    links_failed = sum(
        len(link["attachment_ids"]) for link in links if link["status"] == "failed"
    )
    status = (
        "error"
        if polling_failed or (failed and not created)
        else "partial"
        if failed or upload_failed or links_failed
        else "success"
    )
    message = f"ES polling {status}: {created} created, {failed} failed."
    rejected = sum(row.get("disposition") == "rejected" for row in results)
    if rejected:
        message += f" {rejected} finding(s) were rejected."
    if checkpoint_blocked:
        message += " The next poll will resume from the last confirmed checkpoint."
    if polling_errors:
        first = polling_errors[0]
        message += f" stage={first['stage']} error_type={first['error_type']}"
        if "status_code" in first:
            message += f" status_code={first['status_code']}"
        if "rpc_code" in first:
            message += f" rpc_code={first['rpc_code']}"
        if "reason" in first:
            message += f" reason={first['reason']}"
    result = ActionResult(
        status=status != "error",
        message=message,
        param=params.model_dump(),
    )
    for outcome in results:
        result.add_data(outcome)
    result.set_summary(
        {
            "status": status,
            "created": created,
            "failed": failed,
            "polling_failed": polling_failed,
            "attachments_uploaded": uploaded,
            "attachments_failed": upload_failed,
            "links_queued": links_queued,
            "links_failed": links_failed,
            **({"rejected": rejected} if rejected else {}),
            **({"polling_errors": polling_errors} if polling_errors else {}),
        }
    )
    return app._adapt_action_result(result, app.actions_manager)
