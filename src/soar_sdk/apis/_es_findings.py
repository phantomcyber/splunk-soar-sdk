"""Direct ES public findings calls without shared SOAR authentication."""

__lazy_modules__ = {
    "collections.abc",
    "concurrent.futures",
    "contextlib",
    "httpx2",
    "importlib",
    "json",
    "pydantic",
    "soar_sdk.exceptions",
    "soar_sdk.models.es_finding",
    "ssl",
    "threading",
    "typing",
    "urllib.parse",
    "uuid",
}

import json
import ssl
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from importlib import import_module
from threading import Condition, Event, Lock, Thread
from typing import Any, cast
from urllib.parse import urlsplit
from uuid import UUID

import httpx2
from pydantic import SecretStr, ValidationError

from soar_sdk.exceptions import (
    FindingAPIError,
    FindingAuthorizationError,
    FindingConfigurationError,
    FindingRateLimitError,
    FindingTimeoutError,
    FindingUnavailableError,
    FindingValidationError,
)
from soar_sdk.models.es_finding import (
    CreateFindingRequest,
    CreateFindingResponse,
    FindingCreateResult,
)

_MAX_CONCURRENT_FINDING_CREATES = 5
_ES_FINDING_TIMEOUT = 30.0

# OpenSSL X509_V_ERR_DEPTH_ZERO_SELF_SIGNED_CERT and
# X509_V_ERR_SELF_SIGNED_CERT_IN_CHAIN, respectively.
_SELF_SIGNED_CERT_REASONS = {
    18: "tls_self_signed_cert",
    19: "tls_self_signed_cert_in_chain",
}


_SETUP_MESSAGE = "ES polling runtime could not be loaded."
_CONTEXT_MESSAGE = "ES polling runtime context is unavailable."
# The bundle's stand-in for the ES token in gateway mode. It is never a credential.
_GATEWAY_PLACEHOLDER_TOKEN = "es-gateway:placeholder"  # noqa: S105


class _RuntimeTransportError(FindingConfigurationError):
    """Transport setup failed before any request could be sent (module-private)."""


class _BridgeContext(tuple):
    """The context exactly as the stock bridge lookup returned it."""

    __slots__ = ()


def _get_runtime_es_context() -> tuple[str, str | SecretStr] | None:
    """Read the bundle-owned context on demand; classic SOAR has no bridge."""
    bridge = None
    try:
        bridge = import_module("es_poll_api")
    except ModuleNotFoundError as error:
        if error.name == "es_poll_api":
            return None
    except Exception:
        bridge = None
    if bridge is None:
        raise FindingConfigurationError(_SETUP_MESSAGE)
    context = False
    with suppress(Exception):
        context = bridge.get_es_context()
    if context is False:
        # Never forward the bridge's own error text.
        raise FindingConfigurationError(_CONTEXT_MESSAGE)
    if isinstance(context, tuple | list):
        return cast(tuple[str, str | SecretStr], _BridgeContext(context))
    return cast(tuple[str, str | SecretStr] | None, context)


def _acquire_transport(
    factory: Callable[[], Any],
) -> httpx2.BaseTransport | None:
    """Call a transport factory; ``None`` selects the direct client.

    A raising factory or a non-transport result becomes the fixed, unchained
    ``_RuntimeTransportError``, so a placeholder context can never be mistaken for
    a usable direct one.
    """
    failed = False
    transport = None
    try:
        transport = factory()
    except Exception:
        failed = True
    if (
        not failed
        and transport is not None
        and not issubclass(type(transport), httpx2.BaseTransport)
    ):
        failed = True
        with suppress(Exception):
            close = getattr(transport, "close", None)
            if callable(close):
                close()
    # Raise outside the handlers so neither cause nor context carries upstream text.
    if failed:
        raise _RuntimeTransportError(_SETUP_MESSAGE)
    return cast(httpx2.BaseTransport | None, transport)


def _bridge_transport_factory() -> Callable[[], Any] | None:
    """Find the bridge's ``get_es_transport``; ``None`` means no gateway offered.

    A bridge that cannot even be inspected is a setup failure, not a fallback:
    in gateway mode the context holds a placeholder token.
    """
    bridge = None
    factory = None
    failed = False
    try:
        bridge = import_module("es_poll_api")
    except ModuleNotFoundError as error:
        # Only a missing bridge module means no gateway; the rest fail closed.
        failed = error.name != "es_poll_api"
    except Exception:
        failed = True
    if bridge is not None and not failed:
        try:
            factory = getattr(bridge, "get_es_transport", None)
        except Exception:
            failed = True
    # Raise outside the handlers so no upstream text is chained.
    if failed:
        raise _RuntimeTransportError(_SETUP_MESSAGE)
    return factory if callable(factory) else None


def _get_runtime_es_transport() -> httpx2.BaseTransport | None:
    """Ask the bundle for a fresh gateway transport; ``None`` means direct."""
    factory = _bridge_transport_factory()
    return None if factory is None else _acquire_transport(factory)


def _transport_factory_for(context: object) -> Callable[[], Any] | None:
    """Pair the bridge transport with a context only if the bridge produced it."""
    if type(context) is not _BridgeContext:
        return None
    if _bridge_transport_factory() is None:
        return None
    return _get_runtime_es_transport


def _token_value(token: object) -> object:
    return token.get_secret_value() if isinstance(token, SecretStr) else token


def _is_reserved_placeholder(token: object) -> bool:
    return _token_value(token) == _GATEWAY_PLACEHOLDER_TOKEN


def _normalize_legacy_dashboard(dashboard: Any) -> Any:  # noqa: ANN401
    """Preserve the app-qualified dashboard identity and token assignments."""
    if not isinstance(dashboard, Mapping) or "dashboard" in dashboard:
        return dashboard
    if not isinstance(dashboard.get("app"), str) or not isinstance(
        dashboard.get("dashboard_id"), str
    ):
        return dashboard
    normalized = dict(dashboard)
    normalized["dashboard"] = (
        f"{normalized.pop('app')}/{normalized.pop('dashboard_id')}"
    )
    tokens = normalized.get("tokens")
    if isinstance(tokens, list):
        normalized["tokens"] = [
            f"{token['name']}={token['value']}"
            if isinstance(token, Mapping)
            and set(token) == {"name", "value"}
            and isinstance(token["name"], str)
            and isinstance(token["value"], str)
            else token
            for token in tokens
        ]
    return normalized


def _normalize_legacy_finding(
    finding: CreateFindingRequest | Mapping[str, Any],
) -> CreateFindingRequest | Mapping[str, Any]:
    """Adapt existing Finding dictionaries without changing the caller's data."""
    if not isinstance(finding, Mapping):
        return finding
    payload = dict(finding)
    dashboards = payload.get("drilldown_dashboards")
    if isinstance(dashboards, list):
        payload["drilldown_dashboards"] = [
            _normalize_legacy_dashboard(dashboard) for dashboard in dashboards
        ]
    additional_fields = payload.get("additional_fields")
    if isinstance(additional_fields, Mapping):
        payload["additional_fields"] = [
            {"name": name, "value": value} for name, value in additional_fields.items()
        ]
    email = payload.get("email")
    if isinstance(email, Mapping):
        reporter = email.get("reporter")
        if isinstance(reporter, Mapping):
            normalized_reporter = dict(reporter)
            for field in ("to", "cc", "bcc"):
                if isinstance(reporter.get(field), str):
                    normalized_reporter[field] = [reporter[field]]
            payload["email"] = {**email, "reporter": normalized_reporter}
    return payload


def _tls_failure_reason(error: httpx2.RequestError) -> str | None:
    # The transport can preserve TLS errors as explicit causes or implicit context.
    # Bound traversal in case a custom transport supplies a cyclic chain.
    cause: BaseException | None = error
    for _ in range(8):
        if isinstance(cause, ssl.SSLCertVerificationError):
            return _SELF_SIGNED_CERT_REASONS.get(
                getattr(cause, "verify_code", 0), "tls_certificate_verification_failed"
            )
        if isinstance(cause, ssl.SSLError):
            return "tls_error"
        if cause is None:
            break
        cause = cause.__cause__ or cause.__context__
    return None


def _prepare_finding(
    finding: CreateFindingRequest | Mapping[str, Any],
    *,
    base_url: str,
    token: str | SecretStr,
    timeout: float,
    idempotency_key: UUID | None,
) -> tuple[str, str, str]:
    """Validate one finding and the destination; return (payload, secret, endpoint)."""
    if idempotency_key is not None and not isinstance(idempotency_key, UUID):
        raise FindingConfigurationError("ES finding idempotency key must be a UUID.")

    payload = None
    with suppress(ValueError):
        # Serialize before transport so malformed text is a per-finding validation
        # failure, rather than an encoding exception that aborts the whole batch.
        request_data = CreateFindingRequest.model_validate(
            _normalize_legacy_finding(finding)
        )
        if idempotency_key is not None:
            guid = str(idempotency_key)
            if request_data.source_event_guid not in (None, guid):
                raise FindingConfigurationError(
                    "ES finding source_event_guid must match the idempotency key."
                )
            request_data = request_data.model_copy(update={"source_event_guid": guid})
        payload = request_data.model_dump_json(by_alias=True, exclude_none=True)
    if payload is None:
        raise FindingValidationError("Invalid ES finding payload.")

    secret = token.get_secret_value() if isinstance(token, SecretStr) else token
    url = None
    with suppress(TypeError, ValueError, httpx2.InvalidURL):
        urlsplit(base_url)
        url = httpx2.URL(base_url)
    if (
        url is None
        or url.scheme not in {"https", "http"}
        or not url.host
        or url.userinfo
        or url.query
        or url.fragment
        or not isinstance(secret, str)
        or not secret
        or any(character.isspace() or not character.isascii() for character in secret)
        or secret in str(url)
        or not isinstance(timeout, int | float)
        or not 0 < timeout < float("inf")
    ):
        raise FindingConfigurationError("Invalid ES URL, token, or timeout.")

    if url.path in {"", "/"}:
        url = url.copy_with(path="/servicesNS/nobody/missioncontrol")
    return payload, secret, str(url).rstrip("/") + "/public/v2/findings"


def _guarded(call: Callable[[], httpx2.Response]) -> httpx2.Response:
    """Run ``call`` and map every httpx2 failure to a sanitized finding error."""
    response = None
    failure = None
    try:
        response = call()
    except httpx2.TimeoutException:
        failure = FindingTimeoutError("ES finding creation timed out.")
    except httpx2.RequestError as error:
        failure = FindingUnavailableError(
            "ES finding service is unavailable.",
            transport_reason=_tls_failure_reason(error),
        )
    # Raise outside the handlers: neither cause nor context retains an
    # upstream exception that could include credentials or response bodies.
    if failure is not None:
        raise failure
    return cast(httpx2.Response, response)


def _post(
    transport: httpx2.Client, payload: str, secret: str, endpoint: str
) -> httpx2.Response:
    # Building the request directly also keeps any response cookies
    # from being sent on subsequent creates in the shared pool.
    headers = transport.headers.copy()
    headers["Authorization"] = f"Bearer {secret}"
    headers["Content-Type"] = "application/json"
    request = httpx2.Request(
        "POST",
        endpoint,
        content=payload,
        headers=headers,
    )
    return transport.send(request)


def _send_prepared(
    transport: httpx2.Client,
    payload: str,
    secret: str,
    endpoint: str,
    *,
    gateway: bool,
) -> dict[str, Any]:
    """POST one prepared finding through ``transport`` and validate the response."""
    response = _guarded(lambda: _post(transport, payload, secret, endpoint))
    return _interpret(response, secret, gateway=gateway)


def _interpret(
    response: httpx2.Response, secret: str, *, gateway: bool
) -> dict[str, Any]:
    """Map the HTTP status and validate the success body."""
    status = response.status_code
    if gateway and status in {502, 504}:
        # The gateway may have forwarded the write: the outcome is unknown.
        raise FindingTimeoutError("ES finding creation timed out.", status_code=status)
    if status in {401, 403}:
        raise FindingAuthorizationError("ES authorization failed.", status_code=status)
    if status == 429:
        raise FindingRateLimitError("ES rate limit exceeded.", status_code=status)
    if 400 <= status < 500:
        raise FindingValidationError(
            "ES rejected the finding request.", status_code=status
        )
    if 500 <= status < 600:
        raise FindingUnavailableError(
            "ES finding service is unavailable.", status_code=status
        )
    if status != 201:
        raise FindingAPIError(
            "Unexpected ES finding response status.", status_code=status
        )

    created = None
    with suppress(ValidationError):
        created = CreateFindingResponse.model_validate_json(response.content)
    if (
        created is None
        or not created.finding_id.strip()
        or secret in created.finding_id
    ):
        raise FindingAPIError(
            "Invalid ES finding creation response.", status_code=status
        )
    result = created.model_dump(mode="json", by_alias=True, exclude_none=True)
    # Check decoded, normalized response values before returning any fields.
    if json.dumps(secret, ensure_ascii=False)[1:-1] in json.dumps(
        result, ensure_ascii=False
    ):
        raise FindingAPIError(
            "Invalid ES finding creation response.", status_code=status
        )
    return result


def _reject_placeholder(token: object, *, factory_selected: bool) -> None:
    """Never send the bundle's placeholder from a direct client."""
    if _is_reserved_placeholder(token):
        if factory_selected:
            # Raised before any request, so poll retries can keep earlier rows.
            raise _RuntimeTransportError(_CONTEXT_MESSAGE)
        raise FindingConfigurationError(_CONTEXT_MESSAGE)


def _create_es_finding(
    finding: CreateFindingRequest | Mapping[str, Any],
    *,
    base_url: str,
    token: str | SecretStr,
    timeout: float = _ES_FINDING_TIMEOUT,
    idempotency_key: UUID | None = None,
    client: httpx2.Client | None = None,
    transport_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Create one finding and return the validated ES response dictionary.

    Args:
        finding: ES request model or serialized Finding. Legacy dashboards,
            reporter recipients and additional fields are adapted to ES wire format.
        base_url: ES stack origin or OpenAPI server URL, including its namespace
            prefix when already present. The SDK supplies the namespace for an origin.
        token: Execution-scoped ES bearer token from automationOrchestrator.
            Used only for this call, never stored on the API instance.
        timeout: Positive HTTP timeout in seconds; defaults to 30.
        idempotency_key: Optional UUID sent as source_event_guid in the request body.
        client: Optional connection pool owned by a direct bulk request.
        transport_factory: Optional runtime transport factory chosen by the caller
            from the context's source; ``None`` keeps the direct client.

    Raises:
        FindingValidationError: Invalid payload or ES validation rejection.
        FindingConfigurationError: Invalid URL, token, or timeout.
        FindingAuthorizationError: ES returned 401 or 403.
        FindingRateLimitError: ES returned 429.
        FindingTimeoutError: ES timed out; creation may have completed.
        FindingUnavailableError: Transport failure or ES returned 5xx.
        FindingAPIError: Unexpected status or invalid ES success response.
    """
    payload, secret, endpoint = _prepare_finding(
        finding,
        base_url=base_url,
        token=token,
        timeout=timeout,
        idempotency_key=idempotency_key,
    )
    if client is not None:
        return _send_prepared(client, payload, secret, endpoint, gateway=False)

    transport = None
    if transport_factory is not None:
        transport = _acquire_transport(transport_factory)
    if transport is None:
        _reject_placeholder(secret, factory_selected=transport_factory is not None)

        def post_direct() -> httpx2.Response:
            # The whole client lifecycle stays inside the sanitizing boundary.
            with httpx2.Client(timeout=timeout, follow_redirects=False) as direct:
                return _post(direct, payload, secret, endpoint)

        return _interpret(_guarded(post_direct), secret, gateway=False)

    # Gateway mode: this call owns the transport through exactly one client.
    owned = _own_transport(
        transport, timeout=timeout, follow_redirects=False, pool_size=None
    )
    try:
        return _send_prepared(owned, payload, secret, endpoint, gateway=True)
    finally:
        # A close failure must not replace a send error or discard a response.
        with suppress(Exception):
            owned.close()


def _own_transport(
    transport: httpx2.BaseTransport,
    *,
    timeout: float,
    follow_redirects: bool,
    pool_size: int | None,
) -> httpx2.Client:
    """Build the client that owns ``transport``; close it exactly once on failure."""
    failed = False
    owned = None
    try:
        options: dict[str, Any] = {
            "timeout": timeout,
            "follow_redirects": follow_redirects,
            "transport": transport,
        }
        if pool_size is not None:
            # Built inside the guard: a failure here still closes the transport.
            options["limits"] = httpx2.Limits(
                max_connections=pool_size, max_keepalive_connections=pool_size
            )
        owned = httpx2.Client(**options)
    except Exception:
        failed = True
    except BaseException:
        # The original interruption wins, even over an interrupted close.
        with suppress(BaseException):
            transport.close()
        raise
    if failed:
        with suppress(Exception):
            transport.close()
        raise _RuntimeTransportError(_SETUP_MESSAGE)
    return cast(httpx2.Client, owned)


def _bulk_envelope(results: Sequence[FindingCreateResult]) -> dict[str, Any]:
    successful = [result.finding_id for result in results if result.success]
    errors = [
        {
            "index": result.index,
            "error": result.message,
            "error_code": result.error_code,
            "status_code": result.status_code,
        }
        for result in results
        if not result.success
    ]
    return {
        "status": "success" if not errors else "partial" if successful else "error",
        "created": len(successful),
        "failed": len(errors),
        "findings": successful,
        "container_ids": [],
        "errors": errors,
        "results": [
            {**result.model_dump(exclude_none=True), "success": result.success}
            for result in results
        ],
    }


def _create_es_findings_bulk(
    findings: Sequence[Mapping[str, Any]],
    *,
    base_url: str,
    token: str | SecretStr,
    idempotency_keys: Sequence[UUID | None] | None = None,
    transport_factory: Callable[[], Any] | None = None,
) -> dict[str, Any]:
    """Use single POSTs and preserve the classic bulk envelope with ordered results.

    The ES bulk endpoint can reorder successful IDs and omits input indexes.
    Individual requests preserve finding identity for attachment linking.
    """
    indexed_findings = enumerate(findings)

    def create(
        item: tuple[int, Mapping[str, Any]], client: httpx2.Client | None = None
    ) -> FindingCreateResult:
        index, finding = item
        try:
            response = _create_es_finding(
                finding,
                base_url=base_url,
                token=token,
                idempotency_key=idempotency_keys[index]
                if idempotency_keys is not None
                else None,
                client=client,
            )
        except FindingAPIError as error:
            return FindingCreateResult(
                index=index,
                error_code=error.error_code,
                message=error.message,
                status_code=error.status_code,
                transport_reason=(
                    error.transport_reason
                    if isinstance(error, FindingUnavailableError)
                    else None
                ),
            )
        return FindingCreateResult(index=index, finding_id=response["finding_id"])

    def failure_row(index: int, error: FindingAPIError) -> FindingCreateResult:
        return FindingCreateResult(
            index=index,
            error_code=error.error_code,
            message=error.message,
            status_code=error.status_code,
            transport_reason=(
                error.transport_reason
                if isinstance(error, FindingUnavailableError)
                else None
            ),
        )

    shared = None
    prepared: dict[int, tuple[str, str, str]] = {}
    failed_rows: dict[int, FindingCreateResult] = {}
    if transport_factory is not None:
        # Prepare every item once, in input order, keeping its request or failure.
        for index, finding in enumerate(findings):
            try:
                prepared[index] = _prepare_finding(
                    finding,
                    base_url=base_url,
                    token=token,
                    timeout=_ES_FINDING_TIMEOUT,
                    idempotency_key=idempotency_keys[index]
                    if idempotency_keys is not None
                    else None,
                )
            except FindingAPIError as error:
                failed_rows[index] = failure_row(index, error)
        if not prepared:
            # Nothing would be sent: acquire nothing and build no client.
            return _bulk_envelope([failed_rows[index] for index in sorted(failed_rows)])
        # Setup runs outside the per-item mapper so a failure aborts the batch
        # before any write instead of becoming a configuration row.
        shared = _acquire_transport(transport_factory)
        if shared is None:
            _reject_placeholder(token, factory_selected=True)
    elif findings:
        _reject_placeholder(token, factory_selected=False)

    if shared is not None:

        def send(index: int, client: httpx2.Client) -> FindingCreateResult:
            payload, secret, endpoint = prepared[index]
            try:
                response = _send_prepared(
                    client, payload, secret, endpoint, gateway=True
                )
            except FindingAPIError as error:
                return failure_row(index, error)
            return FindingCreateResult(index=index, finding_id=response["finding_id"])

        client = _own_transport(
            shared,
            timeout=_ES_FINDING_TIMEOUT,
            follow_redirects=False,
            pool_size=min(len(prepared), _MAX_CONCURRENT_FINDING_CREATES),
        )
        sent = _run_bulk(sorted(prepared), client, send, suppress_close_errors=True)
        merged = {**failed_rows, **sent}
        return _bulk_envelope([merged[index] for index in sorted(merged)])

    if len(findings) < 2:
        results = [create(item) for item in indexed_findings]
    else:
        pool_size = min(len(findings), _MAX_CONCURRENT_FINDING_CREATES)
        client = httpx2.Client(
            timeout=_ES_FINDING_TIMEOUT,
            follow_redirects=False,
            limits=httpx2.Limits(
                max_connections=pool_size, max_keepalive_connections=pool_size
            ),
        )
        sent = _run_bulk(
            range(len(findings)),
            client,
            lambda index, shared_client: create(
                (index, findings[index]), shared_client
            ),
            suppress_close_errors=False,
        )
        results = [sent[index] for index in sorted(sent)]
    return _bulk_envelope(results)


def _run_bulk(
    indexes: Sequence[int],
    client: httpx2.Client,
    send: Callable[[int, httpx2.Client], FindingCreateResult],
    *,
    suppress_close_errors: bool,
) -> dict[int, FindingCreateResult]:
    """Run ``send`` for each index over one client; close the client exactly once.

    Used by direct and gateway bulk creation alike. The caller builds the client
    (a direct pool, or one that owns the bundle's transport); this helper owns it
    from here on and closes it on success, failure and interruption.
    ``suppress_close_errors`` is the close policy: the gateway path never lets a
    close failure replace results, while the direct path propagates it as before.
    """
    workers = min(len(indexes), _MAX_CONCURRENT_FINDING_CREATES)

    def close_client() -> None:
        if suppress_close_errors:
            with suppress(Exception):
                client.close()
        else:
            client.close()

    if len(indexes) < 2:
        try:
            return {index: send(index, client) for index in indexes}
        finally:
            close_client()

    try:
        executor = ThreadPoolExecutor(max_workers=workers)
    except BaseException:
        # The client owns the transport: close it once and keep the original error.
        with suppress(Exception):
            client.close()
        raise

    cleanup = Lock()
    claimed: list[bool] = []
    finished = Event()
    # Track sends independently of the executor's worker registry: an interrupted
    # worker start can leave a running worker the executor cannot join.
    sends = Condition()
    state = {"active": 0, "closing": False}

    def tracked(index: int) -> tuple[int, FindingCreateResult]:
        with sends:
            if state["closing"]:
                raise RuntimeError("Batch cleanup has started.")
            state["active"] += 1
        try:
            return index, send(index, client)
        finally:
            with sends:
                state["active"] -= 1
                sends.notify_all()

    def close_batch() -> None:
        # Cleanup errors never replace results or an interruption. The
        # transport closes exactly once: the first caller cleans up, and any other
        # caller waits until that cleanup has finished.
        with cleanup:
            first = not claimed
            claimed.append(True)
        if not first:
            while True:
                try:
                    finished.wait()
                    return
                except BaseException:  # noqa: S112
                    continue
        try:
            # Nothing is queued after a normal run; after an interruption this
            # keeps cleanup from starting writes that never began. Waits are
            # repeated if interrupted, so the client never closes under a running
            # worker; each worker is bounded by its request timeout.
            while True:
                try:
                    executor.shutdown(cancel_futures=True)
                    with sends:
                        state["closing"] = True
                        while state["active"]:
                            sends.wait()
                    break
                except BaseException:  # noqa: S112
                    continue
        finally:
            try:
                close_client()
            finally:
                finished.set()

    try:
        results = list(executor.map(tracked, indexes))
    except BaseException:
        # Close the admission gate first: a worker that already left the queue
        # must not start a write once cleanup is under way.
        while True:  # a second interruption must not skip closing the gate
            try:
                with sends:
                    state["closing"] = True
                break
            except BaseException:  # noqa: S112
                continue
        try:
            executor.shutdown(wait=False, cancel_futures=True)
            Thread(target=close_batch, daemon=True).start()
        except BaseException:
            # Cancelling or starting the cleanup thread failed (even by a second
            # interruption): wait for in-flight workers, then close once, inline.
            # The original interruption is the one re-raised below, even if this
            # single close attempt is itself interrupted.
            with suppress(BaseException):
                close_batch()
        raise
    close_batch()
    return dict(results)
