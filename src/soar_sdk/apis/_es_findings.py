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
}

import json
import ssl
from collections.abc import Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext, suppress
from importlib import import_module
from threading import Thread
from typing import Any, cast
from urllib.parse import urlsplit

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
        raise FindingConfigurationError("ES polling runtime could not be loaded.")
    context = False
    with suppress(Exception):
        context = bridge.get_es_context()
    if context is False:
        raise FindingConfigurationError(
            "ES polling requires an execution URL and token."
        )
    return cast(tuple[str, str | SecretStr] | None, context)


def _get_runtime_es_transport() -> httpx2.BaseTransport | None:
    """Read the bundle-owned ES transport on demand; None means a direct connection.

    Runtimes that route sandbox ES traffic through a gateway define
    ``es_poll_api.get_es_transport()``. Older bundles and classic SOAR lack it.
    A failing or invalid transport never falls back to a direct connection.
    """
    bridge = None
    try:
        bridge = import_module("es_poll_api")
    except ModuleNotFoundError as error:
        if error.name == "es_poll_api":
            return None
    except Exception:
        bridge = None
    if bridge is None:
        raise FindingConfigurationError("ES polling runtime could not be loaded.")
    transport: object = False
    with suppress(Exception):
        factory = getattr(bridge, "get_es_transport", None)
        if factory is None:
            return None
        transport = factory()
    if transport is not None and not isinstance(transport, httpx2.BaseTransport):
        raise FindingConfigurationError("ES polling transport could not be loaded.")
    return transport


def _discard_transport(transport: httpx2.BaseTransport | None) -> None:
    """Release a runtime transport that no client took ownership of."""
    if transport is not None:
        with suppress(Exception):
            transport.close()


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


def _create_es_finding(
    finding: CreateFindingRequest | Mapping[str, Any],
    *,
    base_url: str,
    token: str | SecretStr,
    timeout: float = _ES_FINDING_TIMEOUT,
    client: httpx2.Client | None = None,
    transport: httpx2.BaseTransport | None = None,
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
        client: Optional connection pool owned by a direct bulk request.
        transport: Optional runtime transport for the call's own client. The call
            owns and closes it; a bulk ``client`` already owns the batch's.

    Raises:
        FindingValidationError: Invalid payload or ES validation rejection.
        FindingConfigurationError: Invalid URL, token, or timeout.
        FindingAuthorizationError: ES returned 401 or 403.
        FindingRateLimitError: ES returned 429.
        FindingTimeoutError: ES timed out; creation may have completed.
        FindingUnavailableError: Transport failure or ES returned 5xx.
        FindingAPIError: Unexpected status or invalid ES success response.
    """
    payload = None
    with suppress(ValueError):
        # Serialize before transport so malformed text is a per-finding validation
        # failure, rather than an encoding exception that aborts the whole batch.
        payload = CreateFindingRequest.model_validate(
            _normalize_legacy_finding(finding)
        ).model_dump_json(by_alias=True, exclude_none=True)
    if payload is None:
        _discard_transport(transport)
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
        _discard_transport(transport)
        raise FindingConfigurationError("Invalid ES URL, token, or timeout.")

    if url.path in {"", "/"}:
        url = url.copy_with(path="/servicesNS/nobody/missioncontrol")
    endpoint = str(url).rstrip("/") + "/public/v2/findings"
    response = None
    failure = None
    try:
        with (
            nullcontext(client)
            if client is not None
            else httpx2.Client(
                timeout=timeout, follow_redirects=False, transport=transport
            )
        ) as session:
            # Building the request directly also keeps any response cookies
            # from being sent on subsequent creates in the shared pool.
            headers = session.headers.copy()
            headers["Authorization"] = f"Bearer {secret}"
            headers["Content-Type"] = "application/json"
            request = httpx2.Request(
                "POST",
                endpoint,
                content=payload,
                headers=headers,
            )
            response = session.send(request)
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
    response = cast(httpx2.Response, response)

    status = response.status_code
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


def _create_es_findings_bulk(
    findings: Sequence[Mapping[str, Any]],
    *,
    base_url: str,
    token: str | SecretStr,
    transport: httpx2.BaseTransport | None = None,
) -> dict[str, Any]:
    """Use single POSTs and preserve the classic bulk envelope with ordered results.

    The ES bulk endpoint can reorder successful IDs and omits input indexes.
    Individual requests preserve finding identity for attachment linking.
    A runtime ``transport`` is owned by the batch's one client and closed with
    it, so it must accept concurrent requests from the worker pool.
    """
    indexed_findings = enumerate(findings)

    def create(
        item: tuple[int, Mapping[str, Any]],
        client: httpx2.Client | None = None,
        transport: httpx2.BaseTransport | None = None,
    ) -> FindingCreateResult:
        index, finding = item
        try:
            response = _create_es_finding(
                finding,
                base_url=base_url,
                token=token,
                client=client,
                transport=transport,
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

    if not findings:
        _discard_transport(transport)
        results = []
    elif len(findings) < 2:
        results = [create(item, transport=transport) for item in indexed_findings]
    else:
        workers = min(len(findings), _MAX_CONCURRENT_FINDING_CREATES)
        executor = ThreadPoolExecutor(max_workers=workers)
        client = httpx2.Client(
            timeout=_ES_FINDING_TIMEOUT,
            follow_redirects=False,
            limits=httpx2.Limits(
                max_connections=workers, max_keepalive_connections=workers
            ),
            # A runtime transport manages its own pooling; the worker count
            # still bounds concurrent requests.
            transport=transport,
        )

        def close_batch() -> None:
            try:
                executor.shutdown()
            finally:
                client.close()

        try:
            results = list(
                executor.map(lambda item: create(item, client), indexed_findings)
            )
        except BaseException:
            # Let ingestion report its timeout immediately. Requests already
            # in flight keep their deadlines and release the pool when done.
            executor.shutdown(wait=False, cancel_futures=True)
            Thread(target=close_batch, daemon=True).start()
            raise
        else:
            close_batch()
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
