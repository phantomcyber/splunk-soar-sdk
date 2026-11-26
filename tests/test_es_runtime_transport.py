"""Direct ES finding requests carried by a runtime-supplied transport."""

import json
import sys
import traceback
from collections.abc import Generator
from threading import Barrier, Lock
from types import ModuleType, SimpleNamespace

import httpx2
import pytest

from soar_sdk.apis._es_findings import (
    _create_es_finding,
    _create_es_findings_bulk,
    _get_runtime_es_transport,
)
from soar_sdk.exceptions import (
    FindingAPIError,
    FindingConfigurationError,
    FindingRateLimitError,
    FindingTimeoutError,
    FindingUnavailableError,
    FindingValidationError,
)
from soar_sdk.models.finding import Finding
from soar_sdk.params import OnESPollParams

ORIGIN = "https://es.example:8089"
ENDPOINT = ORIGIN + "/servicesNS/nobody/missioncontrol/public/v2/findings"
TOKEN = "execution-only-secret"
CREATED = {"_time": "2026-11-11T12:00:00+00:00", "finding_id": "opaque@@notable@@id"}
MINIMAL = {"rule_title": "Reported phishing", "security_domain": "threat"}


class GatewayTransport(httpx2.MockTransport):
    """Stands in for the runtime's gateway transport; records traffic and closure."""

    def __init__(self, handler=None):
        self.requests: list[httpx2.Request] = []
        self.closed = 0
        self._lock = Lock()

        def record(request: httpx2.Request) -> httpx2.Response:
            request.read()
            with self._lock:
                self.requests.append(request)
            if handler is not None:
                return handler(request)
            return httpx2.Response(
                201,
                json={
                    **CREATED,
                    "finding_id": json.loads(request.content)["rule_title"],
                },
            )

        super().__init__(record)

    def close(self) -> None:
        with self._lock:
            self.closed += 1


def install_bridge(monkeypatch, **functions) -> SimpleNamespace:
    bridge = SimpleNamespace(**{"get_es_context": lambda: (ORIGIN, TOKEN), **functions})
    monkeypatch.setitem(sys.modules, "es_poll_api", bridge)
    return bridge


def assert_finding_request(request: httpx2.Request, payload: dict) -> None:
    assert request.method == "POST"
    assert str(request.url) == ENDPOINT
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["Content-Type"] == "application/json"
    assert "Cookie" not in request.headers
    assert "ph-auth-token" not in request.headers
    assert request.extensions["timeout"]["read"] == 30.0
    assert json.loads(request.content) == payload


def test_single_create_is_carried_by_runtime_transport(
    app_with_action, monkeypatch, httpx2_mock
):
    gateway = GatewayTransport()
    bridge_calls = []
    install_bridge(
        monkeypatch, get_es_transport=lambda: bridge_calls.append(1) or gateway
    )

    result = app_with_action.soar_client.create_finding(MINIMAL)

    assert result == {**CREATED, "finding_id": MINIMAL["rule_title"]}
    assert len(gateway.requests) == 1
    assert_finding_request(gateway.requests[0], MINIMAL)
    assert gateway.closed == 1
    assert bridge_calls == [1]
    # Nothing reached a direct connection.
    assert not httpx2_mock.calls


def test_bulk_create_shares_runtime_transport_across_concurrent_workers(
    app_with_action, monkeypatch, httpx2_mock
):
    # Every request waits until five are in flight: the pool still runs
    # concurrently when a single runtime transport carries the whole batch.
    in_flight = Barrier(5, timeout=5)

    def respond(request):
        in_flight.wait()
        return httpx2.Response(
            201,
            json={**CREATED, "finding_id": json.loads(request.content)["rule_title"]},
        )

    transports = []

    def get_es_transport():
        transports.append(GatewayTransport(respond))
        return transports[-1]

    install_bridge(monkeypatch, get_es_transport=get_es_transport)
    findings = [{**MINIMAL, "rule_title": f"finding-{index}"} for index in range(10)]

    result = app_with_action.soar_client.create_findings_bulk(findings)

    assert len(transports) == 1
    gateway = transports[0]
    assert result["status"] == "success"
    assert result["findings"] == [finding["rule_title"] for finding in findings]
    assert [entry["index"] for entry in result["results"]] == list(range(10))
    assert len(gateway.requests) == 10
    for request in gateway.requests:
        assert_finding_request(request, json.loads(request.content))
    assert sorted(json.loads(r.content)["rule_title"] for r in gateway.requests) == (
        sorted(finding["rule_title"] for finding in findings)
    )
    assert gateway.closed == 1
    assert not httpx2_mock.calls


@pytest.mark.parametrize("findings", [[], [MINIMAL], [{}]])
def test_small_bulk_releases_runtime_transport(
    app_with_action, monkeypatch, httpx2_mock, findings
):
    gateway = GatewayTransport()
    install_bridge(monkeypatch, get_es_transport=lambda: gateway)

    result = app_with_action.soar_client.create_findings_bulk(findings)

    assert len(result["results"]) == len(findings)
    assert len(gateway.requests) == sum(1 for finding in findings if finding)
    assert gateway.closed == 1
    assert not httpx2_mock.calls


@pytest.mark.parametrize(
    "finding, base_url, error",
    [
        ({}, ORIGIN, FindingValidationError),
        (MINIMAL, "ftp://es.example", FindingConfigurationError),
    ],
)
def test_rejected_single_create_releases_runtime_transport(finding, base_url, error):
    gateway = GatewayTransport()
    with pytest.raises(error):
        _create_es_finding(finding, base_url=base_url, token=TOKEN, transport=gateway)
    assert not gateway.requests
    assert gateway.closed == 1


def test_failed_release_does_not_mask_rejection():
    class FailingClose(GatewayTransport):
        def close(self):
            raise RuntimeError(TOKEN)

    with pytest.raises(FindingValidationError) as caught:
        _create_es_finding({}, base_url=ORIGIN, token=TOKEN, transport=FailingClose())
    assert TOKEN not in "".join(traceback.format_exception(caught.value))


@pytest.mark.parametrize(
    "handler, error",
    [
        (lambda request: httpx2.Response(429), FindingRateLimitError),
        (lambda request: httpx2.Response(503), FindingUnavailableError),
        (
            lambda request: (_ for _ in ()).throw(
                httpx2.ReadTimeout(TOKEN, request=request)
            ),
            FindingTimeoutError,
        ),
        (
            lambda request: (_ for _ in ()).throw(
                httpx2.ConnectError(TOKEN, request=request)
            ),
            FindingUnavailableError,
        ),
    ],
)
def test_runtime_transport_keeps_error_mapping(handler, error):
    gateway = GatewayTransport(handler)
    with pytest.raises(error) as caught:
        _create_es_finding(MINIMAL, base_url=ORIGIN, token=TOKEN, transport=gateway)
    assert len(gateway.requests) == 1
    assert gateway.closed == 1
    assert TOKEN not in "".join(traceback.format_exception(caught.value))


def test_runtime_transport_never_follows_redirects():
    gateway = GatewayTransport(
        lambda request: httpx2.Response(302, headers={"Location": ORIGIN + "/other"})
    )
    with pytest.raises(FindingAPIError) as caught:
        _create_es_finding(MINIMAL, base_url=ORIGIN, token=TOKEN, transport=gateway)
    assert caught.value.status_code == 302
    assert len(gateway.requests) == 1


def test_bulk_function_without_transport_keeps_direct_connection(httpx2_mock):
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    result = _create_es_findings_bulk([MINIMAL] * 3, base_url=ORIGIN, token=TOKEN)
    assert result["created"] == 3
    assert route.call_count == 3


@pytest.mark.parametrize(
    "functions",
    [{}, {"get_es_transport": lambda: None}],
    ids=["older-runtime", "no-gateway"],
)
@pytest.mark.parametrize("operation", ["create_finding", "create_findings_bulk"])
def test_bridge_without_transport_connects_directly(
    app_with_action, monkeypatch, httpx2_mock, functions, operation
):
    install_bridge(monkeypatch, **functions)
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    api = app_with_action.soar_client

    if operation == "create_finding":
        assert api.create_finding(MINIMAL) == CREATED
    else:
        assert api.create_findings_bulk([MINIMAL, MINIMAL])["created"] == 2
    assert route.calls
    for call in route.calls:
        assert_finding_request(call.request, MINIMAL)


class BrokenAttribute(ModuleType):
    def __getattr__(self, name):
        raise RuntimeError(TOKEN)


def raise_secret():
    raise RuntimeError(TOKEN)


@pytest.mark.parametrize(
    "bridge",
    [
        SimpleNamespace(
            get_es_context=lambda: (ORIGIN, TOKEN), get_es_transport=raise_secret
        ),
        SimpleNamespace(
            get_es_context=lambda: (ORIGIN, TOKEN), get_es_transport=lambda: object()
        ),
    ],
    ids=["raises", "not-a-transport"],
)
@pytest.mark.parametrize("operation", ["create_finding", "create_findings_bulk"])
def test_failing_runtime_transport_never_falls_back(
    app_with_action, monkeypatch, mocker, httpx2_mock, bridge, operation
):
    monkeypatch.setitem(sys.modules, "es_poll_api", bridge)
    api = app_with_action.soar_client
    post = mocker.patch.object(api, "post")

    with pytest.raises(FindingConfigurationError, match="transport") as caught:
        getattr(api, operation)(
            MINIMAL if operation == "create_finding" else [MINIMAL, MINIMAL]
        )

    assert caught.value.__context__ is None
    assert TOKEN not in "".join(traceback.format_exception(caught.value))
    assert not httpx2_mock.calls
    post.assert_not_called()


def test_broken_bridge_attribute_lookup_is_a_configuration_error(monkeypatch):
    bridge = BrokenAttribute("es_poll_api")
    monkeypatch.setitem(sys.modules, "es_poll_api", bridge)
    with pytest.raises(FindingConfigurationError, match="transport") as caught:
        _get_runtime_es_transport()
    assert caught.value.__context__ is None


@pytest.mark.parametrize(
    "error", [ModuleNotFoundError(TOKEN, name="dependency"), RuntimeError(TOKEN)]
)
def test_broken_bridge_import_is_a_configuration_error(mocker, error):
    mocker.patch("soar_sdk.apis._es_findings.import_module", side_effect=error)
    with pytest.raises(FindingConfigurationError) as caught:
        _get_runtime_es_transport()
    assert caught.value.__context__ is None
    assert TOKEN not in "".join(traceback.format_exception(caught.value))


def test_classic_soar_has_no_runtime_transport(monkeypatch):
    monkeypatch.delitem(sys.modules, "es_poll_api", raising=False)
    assert _get_runtime_es_transport() is None


@pytest.mark.parametrize("operation", ["create_finding", "create_findings_bulk"])
def test_classic_proxy_never_reads_transport(app_with_action, mocker, operation):
    api = app_with_action.soar_client
    mocker.patch.object(api, "_get_es_finding_context", return_value=None)
    transport = mocker.patch.object(api, "_get_es_finding_transport")
    post = mocker.patch.object(api, "post")
    post.return_value.json.return_value = {"status": "success"}

    getattr(api, operation)(MINIMAL if operation == "create_finding" else [MINIMAL])

    transport.assert_not_called()
    post.assert_called_once()


def test_runtime_transport_is_resolved_per_operation(
    app_with_action, monkeypatch, httpx2_mock
):
    transports = []

    def get_es_transport():
        transports.append(GatewayTransport())
        return transports[-1]

    install_bridge(monkeypatch, get_es_transport=get_es_transport)
    api = app_with_action.soar_client
    api.create_finding(MINIMAL)
    api.create_finding(MINIMAL)

    assert len(transports) == 2
    assert [len(t.requests) for t in transports] == [1, 1]
    assert [t.closed for t in transports] == [1, 1]
    assert not hasattr(api, "_es_transport")
    assert not httpx2_mock.calls


@pytest.mark.parametrize("operation", ["create_finding", "create_findings_bulk"])
def test_runtime_adapter_can_supply_transport(
    app_with_action, monkeypatch, httpx2_mock, operation
):
    # Adapters override both hooks; no bridge module is involved.
    monkeypatch.delitem(sys.modules, "es_poll_api", raising=False)
    gateway = GatewayTransport()
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (ORIGIN, TOKEN))
    monkeypatch.setattr(api, "_get_es_finding_transport", lambda: gateway)

    if operation == "create_finding":
        api.create_finding(MINIMAL)
    else:
        api.create_findings_bulk([MINIMAL, MINIMAL])

    assert gateway.requests
    for request in gateway.requests:
        assert_finding_request(request, MINIMAL)
    assert gateway.closed == 1
    assert not httpx2_mock.calls


def test_context_only_adapter_reads_bridge_transport(
    app_with_action, monkeypatch, httpx2_mock
):
    gateway = GatewayTransport()
    install_bridge(
        monkeypatch,
        get_es_context=lambda: pytest.fail("adapter context bypassed"),
        get_es_transport=lambda: gateway,
    )
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (ORIGIN, TOKEN))

    api.create_finding(MINIMAL)

    assert len(gateway.requests) == 1
    assert not httpx2_mock.calls


def test_adapter_transport_failure_stops_before_any_request(
    app_with_action, monkeypatch, httpx2_mock
):
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (ORIGIN, TOKEN))

    def unavailable():
        raise FindingConfigurationError("ES gateway unavailable.")

    monkeypatch.setattr(api, "_get_es_finding_transport", unavailable)
    with pytest.raises(FindingConfigurationError, match="gateway"):
        api.create_finding(MINIMAL)
    assert not httpx2_mock.calls


def test_es_poll_sends_findings_through_runtime_transport(
    app_with_action, monkeypatch, mocker, httpx2_mock
):
    app = app_with_action
    gateway = GatewayTransport()
    install_bridge(monkeypatch, get_es_transport=lambda: gateway)
    mocker.patch("soar_sdk.decorators._es_poll.sleep")
    app._es_ingest_config = {"es_security_domain": "threat"}
    app.asset._ingest_state = None
    mocker.patch.object(
        app.soar_client, "get", side_effect=AssertionError("SOAR REST called")
    )
    add_result = mocker.patch.object(app.actions_manager, "add_result")

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title="first", security_domain="identity")
        yield Finding(rule_title="second", security_domain="identity")

    assert poll(OnESPollParams())
    data = add_result.call_args.args[0].get_data()
    assert sorted(item["finding_id"] for item in data) == ["first", "second"]
    assert len(gateway.requests) == 2
    for request in gateway.requests:
        assert request.url == httpx2.URL(ENDPOINT)
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert gateway.closed >= 1
    assert not httpx2_mock.calls


def test_runtime_transport_protocol_marker_is_public():
    import soar_sdk.apis

    assert soar_sdk.apis.ES_RUNTIME_TRANSPORT_PROTOCOL == 1


def test_protocol_marker_is_loaded_before_the_bridge_is_consulted(monkeypatch):
    # Bundles probe sys.modules from inside get_es_context(); the marker's
    # package must already be imported whenever the SDK reads the context.
    from soar_sdk.apis._es_findings import _get_runtime_es_context

    seen = []

    def get_es_context():
        seen.append(sys.modules.get("soar_sdk.apis").ES_RUNTIME_TRANSPORT_PROTOCOL)
        return ORIGIN, TOKEN

    install_bridge(monkeypatch, get_es_context=get_es_context)
    assert _get_runtime_es_context() == (ORIGIN, TOKEN)
    assert seen == [1]
