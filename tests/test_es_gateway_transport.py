"""Gateway runtime transport selection, ownership and outcome mapping (AR-2436)."""

import json
import subprocess
import sys
import threading
import time
import traceback
from types import SimpleNamespace
from uuid import UUID

import httpx2
import pytest
from pydantic import SecretStr

from soar_sdk.apis import _es_findings as es
from soar_sdk.exceptions import (
    FindingAPIError,
    FindingAuthorizationError,
    FindingConfigurationError,
    FindingRateLimitError,
    FindingTimeoutError,
    FindingUnavailableError,
    FindingValidationError,
)

ORIGIN = "https://stack.example:8089"
ENDPOINT = ORIGIN + "/servicesNS/nobody/missioncontrol/public/v2/findings"
PLACEHOLDER = "es-gateway:placeholder"
REAL_TOKEN = "real-runtime-token"
CREATED = b'{"_time": "2026-11-11T12:00:00+00:00", "finding_id": "id-1"}'
FINDING = {"rule_title": "Reported phishing", "security_domain": "threat"}
MIB = 1024 * 1024


SETUP_MESSAGE = "ES polling runtime could not be loaded."
CONTEXT_MESSAGE = "ES polling runtime context is unavailable."
UPSTREAM = b'{"detail": "UPSTREAM-SECRET gateway.internal:9000"}'


def created_for(request, delay=None):
    """201 whose finding_id is derived from the request's rule_title."""
    title = json.loads(request.content)["rule_title"]
    if delay and title in delay:
        time.sleep(delay[title])
    body = {"_time": "2026-11-11T12:00:00+00:00", "finding_id": f"id-{title}"}
    return httpx2.Response(201, content=json.dumps(body).encode())


class FakeTransport(httpx2.BaseTransport):
    """Records requests and closes; mimics the bundle's gateway transport."""

    def __init__(self, status=201, close_error=None, handler=None, body=None, log=None):
        self.requests = []
        self.body = body
        self.closed = 0
        self.closed_event = threading.Event()
        self.close_thread = None
        self.log = log
        self.status = status
        self.close_error = close_error
        self.handler = handler

    def handle_request(self, request):
        self.requests.append(request)
        if self.handler is not None:
            return self.handler(request)
        if self.body is not None:
            return httpx2.Response(self.status, content=self.body)
        return httpx2.Response(
            self.status, content=CREATED if self.status == 201 else b""
        )

    def close(self):
        self.closed += 1
        self.close_thread = threading.current_thread()
        if self.log is not None:
            self.log.append("close")
        self.closed_event.set()
        if self.close_error is not None:
            raise self.close_error


class Bridge:
    """Installs a fake es_poll_api and records every transport it hands out."""

    def __init__(self, monkeypatch, context=(ORIGIN, PLACEHOLDER), **transport_args):
        self.transports = []
        self.calls = 0
        self.factory_threads = []
        self.transport_args = transport_args
        self.raises = None
        self.returns = "transport"
        namespace = SimpleNamespace(get_es_context=lambda: context)
        namespace.get_es_transport = self.get_es_transport
        monkeypatch.setitem(sys.modules, "es_poll_api", namespace)

    def get_es_transport(self):
        self.calls += 1
        self.factory_threads.append(threading.current_thread())
        if self.raises is not None:
            raise self.raises
        if self.returns is None:
            return None
        if self.returns != "transport":
            return self.returns
        transport = FakeTransport(**self.transport_args)
        self.transports.append(transport)
        return transport


class Clients:
    """Records every httpx2.Client the SDK builds, split by transport use."""

    def __init__(self):
        self.gateway = []
        self.direct = []
        self.construct_error = None
        self.close_error = None


@pytest.fixture
def clients(monkeypatch, httpx2_mock):
    """Observe client construction; httpx2_mock makes any real send fail loudly."""
    record = Clients()
    real = httpx2.Client

    # A class, not a function: Python 3.13 evaluates ``httpx2.Client | None``
    # annotations when a function is defined, which needs a type here.
    class Failing(real):
        def __init__(self, *args, **kwargs):
            if record.construct_error is not None:
                raise record.construct_error
            (record.gateway if "transport" in kwargs else record.direct).append(kwargs)
            super().__init__(*args, **kwargs)

        def close(self):
            super().close()
            if record.close_error is not None:
                raise record.close_error

        def __exit__(self, *args):
            super().__exit__(*args)
            if record.close_error is not None:
                raise record.close_error

    monkeypatch.setattr(es.httpx2, "Client", Failing)
    return record


@pytest.fixture
def bridge(monkeypatch, clients):
    return Bridge(monkeypatch)


@pytest.fixture
def soar(app_with_action):
    return app_with_action.soar_client


def test_marker_is_a_plain_int_readable_before_the_context_lookup():
    import soar_sdk.apis as apis

    assert apis.ES_RUNTIME_TRANSPORT_PROTOCOL == 1
    assert type(apis.ES_RUNTIME_TRANSPORT_PROTOCOL) is int
    assert sys.modules["soar_sdk.apis"].ES_RUNTIME_TRANSPORT_PROTOCOL == 1


def test_importing_the_marker_module_does_not_import_httpx2():
    code = (
        "import sys, soar_sdk.apis as a;"
        "assert a.ES_RUNTIME_TRANSPORT_PROTOCOL == 1;"
        "assert 'httpx2' not in sys.modules"
    )
    assert subprocess.run([sys.executable, "-c", code], check=False).returncode == 0


# ---- lookup and acquisition ------------------------------------------------


def test_lookup_returns_none_without_a_bridge_or_a_factory(monkeypatch):
    monkeypatch.delitem(sys.modules, "es_poll_api", raising=False)
    assert es._get_runtime_es_transport() is None
    monkeypatch.setitem(
        sys.modules, "es_poll_api", SimpleNamespace(get_es_context=lambda: None)
    )
    assert es._get_runtime_es_transport() is None
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(get_es_context=lambda: None, get_es_transport="no"),
    )
    assert es._get_runtime_es_transport() is None


def test_lookup_returns_none_when_the_bundle_has_no_gateway(bridge):
    bridge.returns = None
    assert es._get_runtime_es_transport() is None


def test_lookup_returns_a_valid_transport_per_call(bridge):
    first = es._get_runtime_es_transport()
    second = es._get_runtime_es_transport()
    assert isinstance(first, httpx2.BaseTransport)
    assert first is not second


@pytest.mark.parametrize("returns", ["not a transport", 7, object()])
def test_lookup_rejects_a_non_transport_without_leaks(bridge, returns):
    bridge.returns = returns
    with pytest.raises(FindingConfigurationError) as caught:
        es._get_runtime_es_transport()
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


def test_lookup_rejects_a_raising_factory_without_leaks(bridge):
    bridge.raises = RuntimeError(REAL_TOKEN)
    with pytest.raises(FindingConfigurationError) as caught:
        es._get_runtime_es_transport()
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert REAL_TOKEN not in "".join(traceback.format_exception(caught.value))


def test_acquire_closes_a_non_transport_that_has_close_and_ignores_its_failure():
    class Closable:
        closed = 0

        def close(self):
            Closable.closed += 1
            raise RuntimeError("secret detail")

    with pytest.raises(FindingConfigurationError) as caught:
        es._acquire_transport(Closable)
    assert caught.value.message == SETUP_MESSAGE
    assert Closable.closed == 1
    assert caught.value.__context__ is None
    assert "secret detail" not in "".join(traceback.format_exception(caught.value))


def test_acquire_passes_none_through_and_wraps_failures():
    assert es._acquire_transport(lambda: None) is None
    transport = FakeTransport()
    assert es._acquire_transport(lambda: transport) is transport

    def boom():
        raise RuntimeError(REAL_TOKEN)

    with pytest.raises(FindingConfigurationError) as caught:
        es._acquire_transport(boom)
    assert caught.value.message == SETUP_MESSAGE


# ---- public create paths through the transport -----------------------------


def single_create(soar):
    return soar.create_finding(FINDING)


@pytest.mark.parametrize(
    "context", [ORIGIN, ORIGIN + "/servicesNS/nobody/missioncontrol"]
)
def test_create_finding_goes_through_the_transport_and_closes_it_once(
    soar, bridge, clients, monkeypatch, context
):
    Bridge_context = (context, PLACEHOLDER)
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(
            get_es_context=lambda: Bridge_context,
            get_es_transport=bridge.get_es_transport,
        ),
    )
    key = UUID("fea4847f-c832-433e-baaa-d137c5d05884")
    response = soar.create_finding(FINDING, idempotency_key=key)
    assert response["finding_id"] == "id-1"
    (transport,) = bridge.transports
    assert [(r.method, str(r.url)) for r in transport.requests] == [("POST", ENDPOINT)]
    assert transport.requests[0].content.decode().count(str(key)) == 1
    assert transport.closed == 1
    assert bridge.calls == 1
    assert clients.direct == []
    (options,) = clients.gateway
    assert options["follow_redirects"] is False
    assert options["timeout"] == 30.0


def test_create_finding_validates_before_acquiring_a_transport(soar, bridge, clients):
    with pytest.raises(FindingValidationError):
        soar.create_finding({"rule_title": ""})
    assert bridge.calls == 0
    assert clients.direct == clients.gateway == []


def test_cleanup_failure_never_replaces_a_send_error(soar, bridge, clients):
    bridge.transport_args = {
        "close_error": RuntimeError("secret detail"),
        "handler": lambda request: (_ for _ in ()).throw(httpx2.ReadTimeout("slow")),
    }
    with pytest.raises(FindingTimeoutError) as caught:
        single_create(soar)
    assert bridge.transports[0].closed == 1
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "secret detail" not in "".join(traceback.format_exception(caught.value))


def test_cleanup_failure_does_not_discard_a_received_response(soar, bridge, clients):
    bridge.transport_args = {"close_error": RuntimeError("secret detail")}
    assert single_create(soar)["finding_id"] == "id-1"
    assert bridge.transports[0].closed == 1


def test_real_token_with_a_none_factory_falls_back_to_the_direct_client(
    soar, bridge, clients, monkeypatch, httpx2_mock
):
    bridge.returns = None
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(
            get_es_context=lambda: (ORIGIN, REAL_TOKEN),
            get_es_transport=bridge.get_es_transport,
        ),
    )
    route = httpx2_mock.post(ENDPOINT).respond(201, content=CREATED)
    assert single_create(soar)["finding_id"] == "id-1"
    assert bridge.calls == 1
    assert len(clients.direct) == 1
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {REAL_TOKEN}"


@pytest.mark.parametrize("bulk", [False, True])
def test_raising_factory_aborts_before_any_write_or_client(soar, bridge, clients, bulk):
    bridge.raises = RuntimeError(REAL_TOKEN)
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk([FINDING]) if bulk else single_create(soar)
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert clients.direct == clients.gateway == []
    assert bridge.transports == []


@pytest.mark.parametrize("bulk", [False, True])
def test_client_construction_failure_closes_the_transport_once(
    soar, bridge, clients, bulk
):
    clients.construct_error = RuntimeError("secret detail")
    bridge.transport_args = {"close_error": RuntimeError("secret close detail")}
    findings = [FINDING, FINDING]
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk(findings) if bulk else single_create(soar)
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    trace = "".join(traceback.format_exception(caught.value))
    assert "secret close detail" not in trace
    assert "secret detail" not in trace
    assert [t.closed for t in bridge.transports] == [1]
    assert all(not t.requests for t in bridge.transports)


# ---- bulk -------------------------------------------------------------------


def test_bulk_shares_one_transport_across_five_workers_with_client_limits(
    soar, bridge, clients
):
    hold = threading.Event()
    state = {"active": 0, "peak": 0, "peak_while_held": None}
    lock = threading.Lock()

    def handler(request):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        try:
            assert hold.wait(10)
        finally:
            with lock:
                state["active"] -= 1
        return created_for(request)

    def controller():
        try:
            deadline = time.monotonic() + 5
            while state["active"] < 5 and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.3)  # give an oversized pool time to start a sixth send
            state["peak_while_held"] = state["peak"]
        finally:
            hold.set()

    bridge.transport_args = {"handler": handler}
    watcher = threading.Thread(target=controller)
    watcher.start()
    findings = [dict(FINDING, rule_title=f"title {i}") for i in range(8)]
    result = soar.create_findings_bulk(findings)
    assert result["status"] == "success"
    assert [r["index"] for r in result["results"]] == list(range(8))
    assert [r["finding_id"] for r in result["results"]] == [
        f"id-title {i}" for i in range(8)
    ]
    (transport,) = bridge.transports
    assert len(transport.requests) == 8
    assert {(r.method, str(r.url)) for r in transport.requests} == {("POST", ENDPOINT)}
    watcher.join(5)
    assert state["peak_while_held"] == 5  # exactly five sends in flight, never six
    assert state["peak"] == 5
    assert transport.closed == 1
    assert bridge.calls == 1
    assert bridge.factory_threads == [threading.current_thread()]
    assert clients.direct == []
    (options,) = clients.gateway
    assert options["limits"].max_connections == 5
    assert options["limits"].max_keepalive_connections == 5
    assert options["timeout"] == 30.0
    assert options["follow_redirects"] is False


def test_bulk_mixed_validity_keeps_input_order_with_one_transport(
    soar, bridge, clients
):
    # The first valid finding completes last, so completion order differs from input.
    bridge.transport_args = {
        "handler": lambda request: created_for(request, delay={"first": 0.3})
    }
    result = soar.create_findings_bulk(
        [
            dict(FINDING, rule_title="first"),
            {"rule_title": ""},
            dict(FINDING, rule_title="third"),
        ]
    )
    assert [r["index"] for r in result["results"]] == [0, 1, 2]
    assert [r["success"] for r in result["results"]] == [True, False, True]
    assert result["results"][1]["error_code"] == "validation"
    assert result["results"][0]["finding_id"] == "id-first"
    assert result["results"][2]["finding_id"] == "id-third"
    assert result["findings"] == ["id-first", "id-third"]
    assert len(bridge.transports) == 1
    assert clients.direct == []


def test_gateway_bulk_without_sendable_items_acquires_nothing_and_builds_no_client(
    soar, bridge, clients
):
    assert soar.create_findings_bulk([])["status"] == "success"
    assert soar.create_findings_bulk([{"rule_title": ""}, {}])["failed"] == 2
    assert bridge.calls == 0
    assert clients.direct == clients.gateway == []


def test_bulk_single_sendable_item_uses_the_transport_and_aborts_on_failure(
    soar, bridge, clients
):
    assert soar.create_findings_bulk([FINDING])["created"] == 1
    assert len(bridge.transports) == 1
    bridge.raises = RuntimeError(REAL_TOKEN)
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk([FINDING])
    assert caught.value.message == SETUP_MESSAGE
    assert len(bridge.transports) == 1


def test_bulk_close_failure_keeps_the_results(soar, bridge, clients):
    bridge.transport_args = {"close_error": RuntimeError("secret detail")}
    result = soar.create_findings_bulk([FINDING, FINDING])
    assert result["created"] == 2
    assert [t.closed for t in bridge.transports] == [1]


class Interrupt(BaseException):
    pass


def interrupting_bridge(bridge, interrupt, release):
    """Item 0 raises ``interrupt`` only once item 1's request is in flight."""
    in_flight = threading.Event()
    log = []

    def handler(request):
        if b"first" in request.content:
            assert in_flight.wait(5)
            raise interrupt
        in_flight.set()
        assert release.wait(5)
        log.append("worker-done")
        return httpx2.Response(201, content=CREATED)

    bridge.transport_args = {
        "handler": handler,
        "close_error": RuntimeError("secret detail"),
        "log": log,
    }
    return log


INTERRUPT_FINDINGS = [
    dict(FINDING, rule_title="first"),
    dict(FINDING, rule_title="slow"),
]


def test_interruption_hands_cleanup_to_a_daemon_thread_and_reraises(
    soar, bridge, clients, monkeypatch
):
    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", thread_errors.append)
    interrupt, release = Interrupt(), threading.Event()
    log = interrupting_bridge(bridge, interrupt, release)
    started = time.monotonic()
    with pytest.raises(Interrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is interrupt
    assert time.monotonic() - started < 2
    transport = bridge.transports[0]
    assert transport.closed == 0  # the in-flight request still owns the pool
    release.set()
    assert transport.closed_event.wait(5)
    cleanup = transport.close_thread
    cleanup.join(5)
    assert cleanup is not threading.current_thread()
    assert cleanup.daemon
    assert transport.closed == 1
    assert log == ["worker-done", "close"]
    assert thread_errors == []  # the failing close() never escapes the daemon thread


def test_interruption_cleans_up_inline_when_the_thread_start_fails(
    soar, bridge, clients, monkeypatch
):
    class BadThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            # Release the in-flight request only after the start failure, so
            # inline cleanup must wait for it.
            threading.Timer(0.3, release.set).start()
            raise RuntimeError("no threads")

    interrupt, release = Interrupt(), threading.Event()
    log = interrupting_bridge(bridge, interrupt, release)
    monkeypatch.setattr(es, "Thread", BadThread)
    with pytest.raises(Interrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is interrupt
    transport = bridge.transports[0]
    assert transport.closed == 1
    assert transport.close_thread is threading.current_thread()
    assert release.is_set()
    assert log == ["worker-done", "close"]


@pytest.mark.parametrize("bulk", [False, True])
def test_a_base_exception_during_client_construction_closes_the_transport_once(
    soar, bridge, clients, bulk
):
    interrupt = Interrupt()
    clients.construct_error = interrupt
    bridge.transport_args = {"close_error": RuntimeError("secret close detail")}
    with pytest.raises(Interrupt) as caught:
        soar.create_findings_bulk([FINDING, FINDING]) if bulk else single_create(soar)
    assert caught.value is interrupt
    assert [t.closed for t in bridge.transports] == [1]
    assert all(not t.requests for t in bridge.transports)


class Closable:
    """A non-transport return value that has a close method."""

    def __init__(self):
        self.closed = 0

    def close(self):
        self.closed += 1
        raise RuntimeError("secret detail")


@pytest.mark.parametrize("bulk", [False, True])
def test_public_create_rejects_a_non_transport_return_before_any_write(
    soar, bridge, clients, bulk
):
    closable = Closable()
    bridge.returns = closable
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk([FINDING, FINDING]) if bulk else single_create(soar)
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "secret detail" not in "".join(traceback.format_exception(caught.value))
    assert closable.closed == 1
    assert clients.direct == clients.gateway == []


# ---- outcome mapping --------------------------------------------------------


FIXED_MESSAGES = {
    503: "ES finding service is unavailable.",
    500: "ES finding service is unavailable.",
    413: "ES rejected the finding request.",
    400: "ES rejected the finding request.",
    404: "ES rejected the finding request.",
    401: "ES authorization failed.",
    403: "ES authorization failed.",
    429: "ES rate limit exceeded.",
}


@pytest.mark.parametrize(
    ("status", "error", "code"),
    [
        (502, FindingTimeoutError, "timeout"),
        (504, FindingTimeoutError, "timeout"),
        (503, FindingUnavailableError, "unavailable"),
        (413, FindingValidationError, "validation"),
        (401, FindingAuthorizationError, "authorization"),
        (403, FindingAuthorizationError, "authorization"),
        (429, FindingRateLimitError, "rate_limit"),
        (400, FindingValidationError, "validation"),
        (404, FindingValidationError, "validation"),
        (500, FindingUnavailableError, "unavailable"),
    ],
)
def test_gateway_statuses_map_to_their_exact_error(
    soar, bridge, clients, status, error, code
):
    messages = []
    for detail in (UPSTREAM, b'{"other": "ANOTHER-DETAIL internal.host:1234"}', b""):
        bridge.transport_args = {"status": status, "body": detail}
        with pytest.raises(error) as caught:
            single_create(soar)
        assert type(caught.value) is error
        assert caught.value.status_code == status
        assert caught.value.error_code == code
        trace = "".join(traceback.format_exception(caught.value))
        for leaked in ("UPSTREAM-SECRET", "gateway.internal", "ANOTHER-DETAIL"):
            assert leaked not in caught.value.message
            assert leaked not in trace
        messages.append(caught.value.message)
    assert len(set(messages)) == 1  # the message never varies with the body
    if status in FIXED_MESSAGES:
        assert messages[0] == FIXED_MESSAGES[status]


@pytest.mark.parametrize(
    "body",
    [b"{}", b"not json", b'{"_time": "2026-11-11T12:00:00+00:00", "finding_id": " "}'],
)
def test_gateway_invalid_success_body_is_an_api_error(soar, bridge, clients, body):
    bridge.transport_args = {"body": body}
    with pytest.raises(FindingAPIError) as caught:
        single_create(soar)
    assert caught.value.message == "Invalid ES finding creation response."


@pytest.mark.parametrize(
    ("status", "error"),
    [
        (502, FindingUnavailableError),
        (504, FindingUnavailableError),
        (503, FindingUnavailableError),
        (413, FindingValidationError),
    ],
)
def test_direct_mode_keeps_todays_classification(
    soar, monkeypatch, httpx2_mock, clients, status, error
):
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(get_es_context=lambda: (ORIGIN, REAL_TOKEN)),
    )
    httpx2_mock.post(ENDPOINT).respond(status)
    with pytest.raises(FindingAPIError) as caught:
        single_create(soar)
    assert type(caught.value) is error


def test_gateway_413_boundary_uses_the_modelled_one_mib_limit(soar, bridge, clients):
    def handler(request):
        status = 413 if len(request.content) > MIB else 201
        return httpx2.Response(status, content=CREATED if status == 201 else b"")

    bridge.transport_args = {"handler": handler}
    base = len(
        es.CreateFindingRequest.model_validate(
            dict(FINDING, rule_description="")
        ).model_dump_json(by_alias=True, exclude_none=True)
    )
    exact = dict(FINDING, rule_description="x" * (MIB - base))
    assert soar.create_finding(exact)["finding_id"] == "id-1"
    assert len(bridge.transports[0].requests[0].content) == MIB
    with pytest.raises(FindingValidationError) as caught:
        soar.create_finding(
            dict(exact, rule_description=exact["rule_description"] + "x")
        )
    assert caught.value.status_code == 413
    assert len(bridge.transports) == 2


# ---- classic SOAR and the context source ------------------------------------


def test_classic_soar_never_looks_up_a_transport(soar, monkeypatch, mocker):
    monkeypatch.delitem(sys.modules, "es_poll_api", raising=False)
    lookups = mocker.patch.object(es, "_get_runtime_es_transport", create=True)
    post = mocker.patch.object(soar, "post")
    post.return_value.json.return_value = {"finding_id": "classic"}
    assert soar.create_finding(FINDING) == {"finding_id": "classic"}
    post.assert_called_once()
    lookups.assert_not_called()


def delegating_subclass(soar):
    class Delegating(type(soar)):
        def _get_es_finding_context(self):
            return super()._get_es_finding_context()

    soar.__class__ = Delegating
    return soar


def class_level_delegate(soar, monkeypatch):
    original = type(soar)._get_es_finding_context
    monkeypatch.setattr(
        type(soar),
        "_get_es_finding_context",
        lambda self: original(self),
    )
    return soar


def instance_delegate(soar, monkeypatch):
    original = soar._get_es_finding_context
    monkeypatch.setattr(soar, "_get_es_finding_context", lambda: original())
    return soar


@pytest.mark.parametrize(
    "delegate",
    [
        lambda soar, mp: delegating_subclass(soar),
        class_level_delegate,
        instance_delegate,
    ],
    ids=["super-override", "class-replacement", "instance-replacement"],
)
@pytest.mark.parametrize("bulk", [False, True])
def test_delegating_overrides_stay_gateway_paired(
    soar, bridge, clients, monkeypatch, delegate, bulk
):
    delegate(soar, monkeypatch)
    if bulk:
        assert soar.create_findings_bulk([FINDING, FINDING])["created"] == 2
    else:
        assert single_create(soar)["finding_id"] == "id-1"
    assert len(bridge.transports) == 1
    assert clients.direct == []


@pytest.mark.parametrize("bulk", [False, True])
def test_plain_adapter_context_goes_direct_with_its_own_token(
    soar, bridge, clients, monkeypatch, httpx2_mock, bulk
):
    monkeypatch.setattr(
        soar,
        "_get_es_finding_context",
        lambda: ("https://adapter.example", REAL_TOKEN),
    )
    route = httpx2_mock.post(
        "https://adapter.example/servicesNS/nobody/missioncontrol/public/v2/findings"
    ).respond(201, content=CREATED)
    if bulk:
        assert soar.create_findings_bulk([FINDING, FINDING])["created"] == 2
    else:
        assert single_create(soar)["finding_id"] == "id-1"
    assert route.calls.last.request.headers["Authorization"] == f"Bearer {REAL_TOKEN}"
    assert bridge.calls == 0
    assert clients.gateway == []


@pytest.mark.parametrize("token", [PLACEHOLDER, SecretStr(PLACEHOLDER)])
@pytest.mark.parametrize("bulk", [False, True])
def test_repacked_context_with_the_placeholder_fails_closed(
    soar, bridge, clients, monkeypatch, httpx2_mock, token, bulk
):
    monkeypatch.setattr(soar, "_get_es_finding_context", lambda: (ORIGIN, token))
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk([FINDING, FINDING]) if bulk else single_create(soar)
    assert caught.value.message == CONTEXT_MESSAGE
    assert len(httpx2_mock.calls) == 0
    assert clients.direct == clients.gateway == []
    assert bridge.calls == 0


@pytest.mark.parametrize("bulk", [False, True])
def test_selected_factory_returning_none_with_the_placeholder_fails_before_a_client(
    soar, bridge, clients, httpx2_mock, bulk
):
    bridge.returns = None
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk([FINDING, FINDING]) if bulk else single_create(soar)
    assert caught.value.message == CONTEXT_MESSAGE
    assert bridge.calls == 1
    assert len(httpx2_mock.calls) == 0
    assert clients.direct == clients.gateway == []


# ---- fallback equivalence with the existing direct path ---------------------


def observe(call):
    try:
        result = call()
    except BaseException as error:
        return ("raised", type(error).__name__, str(error))
    return ("ok", result["status"], result["created"], result["failed"])


def real_token_bridge(bridge, monkeypatch, *, with_factory):
    namespace = SimpleNamespace(get_es_context=lambda: (ORIGIN, REAL_TOKEN))
    bridge.calls = 0
    if with_factory:
        bridge.returns = None
        namespace.get_es_transport = bridge.get_es_transport
    monkeypatch.setitem(sys.modules, "es_poll_api", namespace)


@pytest.mark.parametrize("failure", ["construct", "close"])
@pytest.mark.parametrize("count", [1, 3])
def test_none_factory_matches_no_factory_for_setup_and_cleanup_failures(
    soar, bridge, clients, monkeypatch, httpx2_mock, failure, count
):
    if failure == "close":
        httpx2_mock.post(ENDPOINT).respond(201, content=CREATED)
    findings = [dict(FINDING, rule_title=f"t{i}") for i in range(count)]
    seen = []
    for with_factory in (False, True):
        real_token_bridge(bridge, monkeypatch, with_factory=with_factory)
        clients.construct_error = (
            RuntimeError("ctor") if failure == "construct" else None
        )
        clients.close_error = RuntimeError("close") if failure == "close" else None
        seen.append(observe(lambda: soar.create_findings_bulk(findings)))
        assert bridge.calls == (1 if with_factory else 0)
    expected = ("raised", "RuntimeError", "ctor" if failure == "construct" else "close")
    assert seen == [expected, expected]


@pytest.mark.parametrize("failure", ["construct", "close"])
def test_two_item_all_invalid_direct_batch_propagates_setup_and_cleanup_errors(
    soar, bridge, clients, monkeypatch, failure
):
    real_token_bridge(bridge, monkeypatch, with_factory=False)
    clients.construct_error = RuntimeError("ctor") if failure == "construct" else None
    clients.close_error = RuntimeError("close") if failure == "close" else None
    seen = observe(lambda: soar.create_findings_bulk([{"rule_title": ""}, {}]))
    assert seen == (
        "raised",
        "RuntimeError",
        "ctor" if failure == "construct" else "close",
    )


def test_factory_present_all_invalid_batch_builds_no_client_unlike_direct(
    soar, bridge, clients, monkeypatch
):
    real_token_bridge(bridge, monkeypatch, with_factory=True)
    clients.construct_error = RuntimeError("ctor")
    clients.close_error = RuntimeError("close")
    assert soar.create_findings_bulk([{"rule_title": ""}, {}])["failed"] == 2
    assert bridge.calls == 0
    assert clients.direct == clients.gateway == []


# ---- code-review regressions (round 1) --------------------------------------


def test_bulk_prepares_every_item_once_before_any_send(soar, bridge, clients, mocker):
    order = []
    real = es._prepare_finding

    def spy(finding, **kwargs):
        order.append("prepare")
        return real(finding, **kwargs)

    mocker.patch.object(es, "_prepare_finding", side_effect=spy)
    bridge.transport_args = {
        "handler": lambda request: (order.append("send"), created_for(request))[1]
    }
    findings = [dict(FINDING, rule_title=f"t{i}") for i in range(4)]
    findings.insert(1, {"rule_title": ""})
    result = soar.create_findings_bulk(findings)
    assert [r["success"] for r in result["results"]] == [True, False, True, True, True]
    assert order[:5] == ["prepare"] * 5  # every item prepared, in order, first
    assert order.count("prepare") == 5  # and exactly once
    assert order.count("send") == 4


@pytest.mark.parametrize("bulk", [False, True])
@pytest.mark.parametrize("with_factory", [False, True])
def test_a_typed_httpx_error_in_direct_client_exit_is_still_sanitized(
    soar, bridge, clients, monkeypatch, httpx2_mock, bulk, with_factory
):
    real_token_bridge(bridge, monkeypatch, with_factory=with_factory)
    httpx2_mock.post(ENDPOINT).respond(201, content=CREATED)
    clients.close_error = httpx2.ReadTimeout("secret detail")
    if bulk:
        result = soar.create_findings_bulk([FINDING])
        row = result["results"][0]
        assert row["error_code"] == "timeout"
        assert "secret detail" not in row["message"]
    else:
        with pytest.raises(FindingTimeoutError) as caught:
            single_create(soar)
        assert caught.value.message == "ES finding creation timed out."
        assert caught.value.__context__ is None


def test_an_invalid_result_whose_close_property_raises_stays_sanitized():
    class Hostile:
        @property
        def close(self):
            raise RuntimeError("secret detail")

    with pytest.raises(FindingConfigurationError) as caught:
        es._acquire_transport(Hostile)
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__context__ is None
    assert "secret detail" not in "".join(traceback.format_exception(caught.value))


def test_executor_construction_failure_closes_the_owned_client_once(
    soar, bridge, clients, mocker
):
    bridge.transport_args = {"close_error": RuntimeError("secret close detail")}
    mocker.patch.object(es, "ThreadPoolExecutor", side_effect=RuntimeError("executor"))
    with pytest.raises(RuntimeError, match="executor"):
        soar.create_findings_bulk([FINDING, FINDING])
    assert [t.closed for t in bridge.transports] == [1]
    assert all(not t.requests for t in bridge.transports)


# ---- code-review regressions (round 2) --------------------------------------


@pytest.mark.parametrize("kind", ["lying", "raising"])
def test_non_transport_with_a_hostile_class_property_is_not_a_transport(kind):
    closed = []

    class Hostile:
        def close(self):
            closed.append(True)

        @property
        def __class__(self):
            if kind == "raising":
                raise RuntimeError("secret detail")
            return httpx2.BaseTransport

    with pytest.raises(FindingConfigurationError) as caught:
        es._acquire_transport(Hostile)
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__context__ is None
    assert "secret detail" not in "".join(traceback.format_exception(caught.value))
    assert closed == [True]  # best-effort cleanup still ran


@pytest.mark.parametrize("count", [1, 3])
def test_bulk_limits_construction_failure_closes_the_transport_once(
    soar, bridge, clients, mocker, count
):
    mocker.patch.object(es.httpx2, "Limits", side_effect=RuntimeError("secret detail"))
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk([FINDING] * count)
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__context__ is None
    assert [t.closed for t in bridge.transports] == [1]
    assert all(not t.requests for t in bridge.transports)


# ---- code-review regressions (round 3) --------------------------------------


class RaisingBridge:
    """A bridge whose get_es_transport lookup itself raises."""

    def get_es_context(self):
        return (ORIGIN, PLACEHOLDER)

    def __getattr__(self, name):
        raise RuntimeError("secret detail")


@pytest.mark.parametrize("bulk", [False, True])
def test_a_raising_factory_attribute_lookup_is_sanitized(
    soar, clients, monkeypatch, bulk
):
    monkeypatch.setitem(sys.modules, "es_poll_api", RaisingBridge())
    with pytest.raises(FindingConfigurationError) as caught:
        soar.create_findings_bulk([FINDING, FINDING]) if bulk else single_create(soar)
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert "secret detail" not in "".join(traceback.format_exception(caught.value))
    assert clients.direct == clients.gateway == []


def test_an_interrupted_thread_start_still_cleans_up_once_and_keeps_the_original(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    log = interrupting_bridge(bridge, original, release)

    class Interrupted:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            threading.Timer(0.2, release.set).start()
            raise KeyboardInterrupt  # a second interruption while starting cleanup

    monkeypatch.setattr(es, "Thread", Interrupted)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is original
    assert [t.closed for t in bridge.transports] == [1]
    assert log == ["worker-done", "close"]


@pytest.mark.parametrize(
    "error",
    [ModuleNotFoundError("secret detail", name="dependency"), RuntimeError("secret")],
    ids=["broken-dependency", "import-error"],
)
def test_a_broken_bridge_import_during_factory_lookup_fails_closed(mocker, error):
    mocker.patch.object(es, "import_module", side_effect=error)
    with pytest.raises(FindingConfigurationError) as caught:
        es._get_runtime_es_transport()
    assert caught.value.message == SETUP_MESSAGE
    assert caught.value.__context__ is None


def test_a_missing_bridge_during_factory_lookup_means_no_gateway(mocker):
    mocker.patch.object(
        es, "import_module", side_effect=ModuleNotFoundError("x", name="es_poll_api")
    )
    assert es._get_runtime_es_transport() is None


def test_cleanup_runs_once_when_the_thread_started_and_then_raised(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    log = interrupting_bridge(bridge, original, release)
    real_thread = threading.Thread

    class StartedThenInterrupted:
        def __init__(self, *args, **kwargs):
            self.thread = real_thread(*args, **kwargs)

        def start(self):
            self.thread.start()  # the daemon cleanup is launched ...
            threading.Timer(0.2, release.set).start()
            raise KeyboardInterrupt  # ... and then startup itself is interrupted

    monkeypatch.setattr(es, "Thread", StartedThenInterrupted)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is original
    # The interruption reaches the caller only after workers finished and the
    # transport closed (the inline fallback waits for the daemon's cleanup).
    assert [t.closed for t in bridge.transports] == [1]
    assert log == ["worker-done", "close"]


def test_an_interrupted_cancellation_still_cleans_up_once_and_keeps_the_original(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    log = interrupting_bridge(bridge, original, release)
    real_executor = es.ThreadPoolExecutor

    class Executor(real_executor):
        def shutdown(self, wait=True, *, cancel_futures=False):
            if not wait:
                threading.Timer(0.2, release.set).start()
                raise KeyboardInterrupt  # a second interruption while cancelling
            return super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(es, "ThreadPoolExecutor", Executor)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is original
    assert [t.closed for t in bridge.transports] == [1]
    assert log == ["worker-done", "close"]


def test_inline_cleanup_cancels_queued_writes_before_waiting_for_running_ones(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    running = threading.Semaphore(0)

    def handler(request):
        running.release()
        assert release.wait(5)
        return created_for(request)

    bridge.transport_args = {"handler": handler}
    real_executor = es.ThreadPoolExecutor

    class Executor(real_executor):
        def map(self, function, *iterables):
            for args in zip(*iterables, strict=True):
                self.submit(function, *args)
            for _ in range(5):  # five workers are busy, the sixth write is queued
                assert running.acquire(timeout=5)
            raise original

        def shutdown(self, wait=True, *, cancel_futures=False):
            if not wait:
                threading.Timer(0.3, release.set).start()
                raise KeyboardInterrupt  # the first cancellation is interrupted too
            return super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(es, "ThreadPoolExecutor", Executor)
    findings = [dict(FINDING, rule_title=f"t{i}") for i in range(6)]
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk(findings)
    assert caught.value is original
    (transport,) = bridge.transports
    assert len(transport.requests) == 5  # the queued sixth write never started
    assert transport.closed == 1


def test_an_interrupted_inline_wait_is_repeated_before_the_transport_closes(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    log = interrupting_bridge(bridge, original, release)
    real_executor = es.ThreadPoolExecutor
    waits = []

    class Executor(real_executor):
        def shutdown(self, wait=True, *, cancel_futures=False):
            if not wait:
                threading.Timer(0.3, release.set).start()
                raise KeyboardInterrupt  # forces the inline fallback
            waits.append(True)
            if len(waits) == 1:
                raise KeyboardInterrupt  # the inline wait itself is interrupted
            return super().shutdown(wait=wait, cancel_futures=cancel_futures)

    monkeypatch.setattr(es, "ThreadPoolExecutor", Executor)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is original
    assert len(waits) == 2  # the wait was repeated
    assert [t.closed for t in bridge.transports] == [1]
    assert log == ["worker-done", "close"]  # never closed under a running worker


def test_an_importable_bridge_whose_factory_lookup_reports_a_missing_bridge_fails_closed(
    soar, clients, monkeypatch
):
    class Odd:
        def get_es_context(self):
            return (ORIGIN, REAL_TOKEN)

        def __getattr__(self, name):
            if name == "get_es_transport":
                raise ModuleNotFoundError("secret detail", name="es_poll_api")
            raise AttributeError(name)  # the import machinery probes other names

    monkeypatch.setitem(sys.modules, "es_poll_api", Odd())
    with pytest.raises(FindingConfigurationError) as caught:
        single_create(soar)
    assert caught.value.message == SETUP_MESSAGE
    assert clients.direct == clients.gateway == []


def test_an_interrupted_completion_wait_is_repeated_before_returning(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    log = interrupting_bridge(bridge, original, release)
    real_thread = threading.Thread
    real_event = threading.Event
    waits = []

    class Flaky(real_event):
        def wait(self, timeout=None):
            if timeout is None:
                waits.append(True)
                if len(waits) == 1:
                    raise KeyboardInterrupt  # the inline completion wait is interrupted
            return super().wait(timeout)

    class StartedThenInterrupted:
        def __init__(self, *args, **kwargs):
            self.thread = real_thread(*args, **kwargs)

        def start(self):
            self.thread.start()  # the daemon claims cleanup ...
            threading.Timer(0.2, release.set).start()
            raise KeyboardInterrupt  # ... then startup itself is interrupted

    monkeypatch.setattr(es, "Thread", StartedThenInterrupted)
    monkeypatch.setattr(es, "Event", Flaky)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is original
    assert len(waits) >= 2  # the completion wait was repeated
    assert [t.closed for t in bridge.transports] == [1]
    assert log == ["worker-done", "close"]


def test_a_worker_the_executor_never_registered_still_finishes_before_close(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    entered = threading.Semaphore(0)
    log = []

    def handler(request):
        entered.release()
        assert release.wait(5)
        log.append("worker-done")
        return created_for(request)

    bridge.transport_args = {"handler": handler, "log": log}
    real_executor = es.ThreadPoolExecutor

    class Executor(real_executor):
        def map(self, function, *iterables):
            # A worker that started but was never registered with the executor.
            args = next(iter(zip(*iterables, strict=True)))
            threading.Thread(target=function, args=args, daemon=True).start()
            assert entered.acquire(timeout=5)
            threading.Timer(0.3, release.set).start()
            raise original

    monkeypatch.setattr(es, "ThreadPoolExecutor", Executor)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk([FINDING, dict(FINDING, rule_title="b")])
    assert caught.value is original
    deadline = time.monotonic() + 5
    while bridge.transports[0].closed == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert log == ["worker-done", "close"]  # close waited for the untracked worker
    assert [t.closed for t in bridge.transports] == [1]


def test_no_new_send_starts_once_cleanup_has_begun(soar, bridge, clients, monkeypatch):
    original = KeyboardInterrupt()
    release = threading.Event()
    entered = threading.Semaphore(0)
    thread_errors = []
    monkeypatch.setattr(threading, "excepthook", thread_errors.append)

    def handler(request):
        entered.release()
        assert release.wait(5)
        return created_for(request)

    bridge.transport_args = {"handler": handler}
    real_executor = es.ThreadPoolExecutor

    class Executor(real_executor):
        def map(self, function, *iterables):
            first, second = list(zip(*iterables, strict=True))
            threading.Thread(target=function, args=first, daemon=True).start()
            assert entered.acquire(timeout=5)
            # A second, unregistered worker starts while cleanup waits for the first.
            late = threading.Timer(0.2, lambda: function(*second))
            threading.Thread(target=late.run, daemon=True).start()
            threading.Timer(0.6, release.set).start()
            raise original

    monkeypatch.setattr(es, "ThreadPoolExecutor", Executor)
    with pytest.raises(KeyboardInterrupt):
        soar.create_findings_bulk([FINDING, dict(FINDING, rule_title="b")])
    (transport,) = bridge.transports
    assert transport.closed_event.wait(5)
    time.sleep(0.2)
    assert len(transport.requests) == 1  # the late worker never sent


def test_a_worker_paused_between_dequeue_and_send_never_posts_after_interruption(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    gate = threading.Event()
    started = threading.Semaphore(0)
    real_executor = es.ThreadPoolExecutor

    def paused(function, *args):
        started.release()  # dequeued by a registered worker, not yet sending
        assert gate.wait(5)
        return function(*args)

    class Executor(real_executor):
        def map(self, function, *iterables):
            for args in zip(*iterables, strict=True):
                self.submit(paused, function, *args)
            assert started.acquire(timeout=5)
            threading.Timer(0.3, gate.set).start()
            raise original

    monkeypatch.setattr(es, "ThreadPoolExecutor", Executor)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk([FINDING, dict(FINDING, rule_title="b")])
    assert caught.value is original
    (transport,) = bridge.transports
    assert transport.closed_event.wait(5)
    assert transport.requests == []  # the paused worker found the gate closed
    assert transport.closed == 1


def test_an_interrupted_close_during_inline_fallback_keeps_the_original(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    release = threading.Event()
    log = interrupting_bridge(bridge, original, release)
    bridge.transport_args["close_error"] = KeyboardInterrupt()  # a distinct one

    class BadThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            threading.Timer(0.2, release.set).start()
            raise RuntimeError("no threads")

    monkeypatch.setattr(es, "Thread", BadThread)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk(INTERRUPT_FINDINGS)
    assert caught.value is original
    assert [t.closed for t in bridge.transports] == [1]  # attempted once, not retried
    assert log == ["worker-done", "close"]


@pytest.mark.parametrize("bulk", [False, True])
def test_an_interrupted_close_after_an_interrupted_construction_keeps_the_original(
    soar, bridge, clients, bulk
):
    original = Interrupt()
    clients.construct_error = original
    bridge.transport_args = {"close_error": KeyboardInterrupt()}  # a distinct one
    with pytest.raises(Interrupt) as caught:
        soar.create_findings_bulk([FINDING, FINDING]) if bulk else single_create(soar)
    assert caught.value is original
    assert [t.closed for t in bridge.transports] == [1]
    assert all(not t.requests for t in bridge.transports)


def test_an_interrupted_gate_closure_is_retried_and_the_original_survives(
    soar, bridge, clients, monkeypatch
):
    original = KeyboardInterrupt()
    real_condition = threading.Condition
    interrupted = []

    class Flaky(real_condition):
        def __enter__(self):
            if (
                threading.current_thread() is threading.main_thread()
                and not interrupted
            ):
                interrupted.append(True)
                raise KeyboardInterrupt  # the first gate acquisition is interrupted
            return super().__enter__()

    real_executor = es.ThreadPoolExecutor

    class Executor(real_executor):
        def map(self, function, *iterables):
            raise original

    monkeypatch.setattr(es, "Condition", Flaky)
    monkeypatch.setattr(es, "ThreadPoolExecutor", Executor)
    with pytest.raises(KeyboardInterrupt) as caught:
        soar.create_findings_bulk([FINDING, dict(FINDING, rule_title="b")])
    assert caught.value is original
    assert interrupted == [True]
    (transport,) = bridge.transports
    assert transport.closed_event.wait(5)
    assert transport.closed == 1
    assert transport.requests == []
