"""Poll- and decorator-level gateway transport behavior (AR-2436)."""

# Fixtures are imported from the sibling test modules, so pytest sees them here.
# ruff: noqa: F811

import json
import logging
import sys
from collections.abc import Generator
from types import SimpleNamespace

import httpx2
import pytest
from pydantic import SecretStr
from respx import MockResponse

from soar_sdk.asset_state import AssetState
from soar_sdk.exceptions import FindingConfigurationError
from soar_sdk.models.finding import Finding
from soar_sdk.params import OnESPollParams

# Shared fixtures and helpers from the sibling RED files.
from tests.test_direct_es_poll import (  # noqa: F401
    attached_finding,
    direct_app,
    outcome,
    poll_attachments,
)
from tests.test_es_gateway_transport import (
    CONTEXT_MESSAGE,
    MIB,
    ORIGIN,
    PLACEHOLDER,
    REAL_TOKEN,
    SETUP_MESSAGE,
    Bridge,
    Closable,
    RaisingBridge,
    class_level_delegate,
    created_for,
    delegating_subclass,
    instance_delegate,
)

SECRET = "secret detail"
REFERENCE = ORIGIN + "/servicesNS/nobody/missioncontrol/v1/lunar_base_proxy"
DIRECT_ENDPOINT = ORIGIN + "/servicesNS/nobody/missioncontrol/public/v2/findings"


def direct_created(request):
    title = json.loads(request.content)["rule_title"]
    return MockResponse(201, json={"_time": "now", "finding_id": f"id-{title}"})


class CountingBridge(Bridge):
    """Bridge whose Nth transport request fails or falls back.

    It also supplies the attachment reference route on the final bridge module,
    so attachment preparation sees the same-origin gateway-shaped route.
    """

    def __init__(
        self,
        monkeypatch,
        *,
        fail_on=None,
        none_on=None,
        context=(ORIGIN, PLACEHOLDER),
        **transport_args,
    ):
        super().__init__(monkeypatch, context=context, **transport_args)
        self.fail_on = fail_on
        self.none_on = none_on
        monkeypatch.setattr(
            sys.modules["es_poll_api"],
            "get_attachment_reference_base_url",
            lambda: REFERENCE,
            raising=False,
        )

    def get_es_transport(self):
        if self.calls + 1 == self.fail_on:
            self.calls += 1
            raise RuntimeError(SECRET)
        if self.calls + 1 == self.none_on:
            self.calls += 1
            return None
        return super().get_es_transport()


class Script:
    """Per-title status script for a transport; records every attempt."""

    def __init__(self, plan):
        self.plan = plan
        self.attempts = []

    def __call__(self, request):
        payload = json.loads(request.content)
        title = payload["rule_title"]
        self.attempts.append((title, payload["source_event_guid"]))
        seen = sum(1 for name, _ in self.attempts if name == title) - 1
        steps = self.plan.get(title, [201])
        status = steps[min(seen, len(steps) - 1)]
        if status == 201:
            return created_for(request)
        return httpx2.Response(status, content=b"")

    def keys(self, title):
        return [key for name, key in self.attempts if name == title]


@pytest.fixture
def gateway(direct_app, monkeypatch):
    return CountingBridge(monkeypatch)


@pytest.fixture
def client_spy(monkeypatch):
    """Record every httpx2.Client the SDK constructs."""
    built = []
    real = httpx2.Client

    # A class, not a function: Python 3.13 evaluates ``httpx2.Client | None``
    # annotations when a function is defined, which needs a type here.
    class Spy(real):
        def __init__(self, *args, **kwargs):
            built.append(kwargs)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx2, "Client", Spy)
    return built


def all_output(caplog, capsys):
    """SDK logs reach the SOAR sink (stdout) as well as the logging module."""
    captured = capsys.readouterr()
    return caplog.text + captured.out + captured.err


def run_poll(app, titles, *, attached=()):
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state
    ran = []

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        ran.append((params.access_token, params.base_url))
        for index, title in enumerate(titles, 1):
            state["cursor"] = index
            yield (
                attached_finding(title)
                if title in attached
                else Finding(rule_title=title)
            )

    ok = poll(OnESPollParams())
    return SimpleNamespace(ok=ok, result=outcome(app), state=state, ran=ran)


def rows(run):
    return {row["index"]: row for row in run.result.get_data()}


def associations(poll_attachments):
    bridge = poll_attachments.bridge.associate_subject_attachments
    return [call.args[0] for call in bridge.call_args_list]


# ---- connector surface and the probe ----------------------------------------


def test_gateway_poll_exposes_no_token_and_the_bundle_origin(
    direct_app, gateway, httpx2_mock
):
    run = run_poll(direct_app, ["a"])
    assert run.ok
    assert run.ran == [(None, ORIGIN)]
    assert run.result.get_summary()["created"] == 1
    probe, create = gateway.transports
    assert probe.requests == []
    assert len(create.requests) == 1
    assert create.closed == 1
    assert PLACEHOLDER not in repr(vars(run.result))


@pytest.mark.parametrize("close_fails", [False, True], ids=["closes", "close-fails"])
def test_probe_is_closed_immediately_even_when_its_close_fails(
    direct_app, monkeypatch, httpx2_mock, caplog, capsys, close_fails
):
    # Only the probe (the first transport) gets the failing close; the write
    # transport is configured from inside the generator, after the probe.
    bridge = CountingBridge(
        monkeypatch, close_error=RuntimeError(SECRET) if close_fails else None
    )
    seen = []

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        seen.append([t.closed for t in bridge.transports])
        bridge.transport_args = {}
        yield Finding(rule_title="a")

    caplog.set_level(logging.DEBUG)
    assert poll(OnESPollParams())
    assert seen == [[1]]  # the probe was already closed once when the generator ran
    assert outcome(direct_app).get_summary()["created"] == 1
    assert [t.closed for t in bridge.transports] == [1, 1]
    assert SECRET not in repr(vars(outcome(direct_app))) + all_output(caplog, capsys)


@pytest.mark.parametrize(
    "returns",
    ["raises", "not a transport", Closable()],
    ids=["raising", "non-transport", "closable-non-transport"],
)
def test_broken_probe_fails_safely_before_the_generator_runs(
    direct_app, gateway, httpx2_mock, caplog, capsys, returns
):
    if returns == "raises":
        gateway.raises = RuntimeError(SECRET)
    else:
        gateway.returns = returns
    caplog.set_level(logging.DEBUG)
    ran = []

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        ran.append(True)
        yield Finding(rule_title="a")

    assert not poll(OnESPollParams())
    assert ran == []
    result = outcome(direct_app)
    assert result.get_message() == SETUP_MESSAGE
    assert SECRET not in repr(vars(result)) + all_output(caplog, capsys)
    assert len(httpx2_mock.calls) == 0


def test_a_raising_factory_attribute_lookup_fails_the_probe_safely(
    direct_app, monkeypatch, httpx2_mock, caplog, capsys
):
    monkeypatch.setitem(sys.modules, "es_poll_api", RaisingBridge())
    caplog.set_level(logging.DEBUG)
    ran = []

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        ran.append(True)
        yield Finding(rule_title="a")

    assert not poll(OnESPollParams())
    assert ran == []
    result = outcome(direct_app)
    assert result.get_message() == SETUP_MESSAGE
    assert SECRET not in repr(vars(result)) + all_output(caplog, capsys)
    assert len(httpx2_mock.calls) == 0


@pytest.mark.parametrize("token", [PLACEHOLDER, SecretStr(PLACEHOLDER)])
@pytest.mark.parametrize("variant", ["plain-context", "selected-none"])
def test_placeholder_context_without_a_transport_is_rejected_by_the_decorator(
    direct_app, gateway, httpx2_mock, client_spy, monkeypatch, variant, token
):
    if variant == "selected-none":
        gateway.returns = None  # bridge-marked context, factory returns None
        monkeypatch.setitem(
            sys.modules["es_poll_api"].__dict__,
            "get_es_context",
            lambda: (ORIGIN, token),
        )
    else:
        monkeypatch.setattr(
            direct_app.soar_client, "_get_es_finding_context", lambda: (ORIGIN, token)
        )
    ran = []

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        ran.append(params.access_token)
        yield Finding(rule_title="a")

    assert not poll(OnESPollParams())
    assert ran == []
    assert outcome(direct_app).get_message() == CONTEXT_MESSAGE
    assert PLACEHOLDER not in repr(vars(outcome(direct_app)))
    assert len(httpx2_mock.calls) == 0
    assert client_spy == []


def test_selected_factory_returning_none_with_a_real_token_polls_directly(
    direct_app, monkeypatch, httpx2_mock, client_spy
):
    bridge = CountingBridge(monkeypatch, context=(ORIGIN, REAL_TOKEN))
    bridge.returns = None
    httpx2_mock.post(DIRECT_ENDPOINT).mock(side_effect=direct_created)
    run = run_poll(direct_app, ["a"])
    assert run.ok
    (token, base_url) = run.ran[0]
    assert token.get_secret_value() == REAL_TOKEN  # a SecretStr, not None
    assert base_url == ORIGIN
    assert rows(run)[0]["finding_id"] == "id-a"
    assert bridge.calls == 2  # the probe and the write both consulted the factory
    assert len(client_spy) == 1  # one direct client for the single create
    request = httpx2_mock.calls.last.request
    assert request.headers["Authorization"] == f"Bearer {REAL_TOKEN}"


@pytest.mark.parametrize(
    "delegate",
    [
        lambda soar, mp: delegating_subclass(soar),
        class_level_delegate,
        instance_delegate,
    ],
    ids=["super-override", "class-replacement", "instance-replacement"],
)
def test_delegating_overrides_are_gateway_paired_in_the_decorated_poll(
    direct_app, gateway, httpx2_mock, client_spy, monkeypatch, delegate
):
    delegate(direct_app.soar_client, monkeypatch)
    run = run_poll(direct_app, ["a"])
    assert run.ok
    assert run.ran == [(None, ORIGIN)]
    assert len(gateway.transports[-1].requests) == 1
    assert [kw for kw in client_spy if "transport" not in kw] == []


# ---- App.handle and the decorator --------------------------------------------


def handle_input(simple_action_input):
    raw = simple_action_input.model_dump()
    raw["identifier"] = "on_es_poll"
    raw["action"] = "on es poll"
    raw["parameters"] = [{}]
    raw["config"]["ingest"] = {"es_security_domain": "threat"}
    return json.dumps(raw)


UPSTREAM = "UPSTREAM-DETAIL gateway.internal:9000"


def flaky_bridge(monkeypatch, after):
    """Real stock lookup over a bridge whose get_es_context raises once, then ``after``."""
    state = {"calls": 0}

    def get_es_context():
        state["calls"] += 1
        if state["calls"] == 1:
            raise RuntimeError(UPSTREAM)
        return after

    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(get_es_context=get_es_context),
    )
    return state


def test_handle_survives_a_real_context_failure_without_classic_fall_through(
    direct_app, simple_action_input, mocker, monkeypatch, httpx2_mock, caplog, capsys
):
    app = direct_app
    mocker.stop(app.actions_manager.add_result)
    state = flaky_bridge(monkeypatch, after=None)  # a later lookup would pick classic
    ran = []

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        ran.append(params.access_token)
        yield Finding(rule_title="a")

    caplog.set_level(logging.DEBUG)
    app.handle(handle_input(simple_action_input))  # must not raise
    result = app.actions_manager.get_action_results()[-1]
    assert not result.get_status()
    assert result.get_message() == CONTEXT_MESSAGE
    assert "UPSTREAM-DETAIL" not in repr(vars(result)) + all_output(caplog, capsys)
    # No generator step and no classic /rest/asset call (direct_app forbids it).
    assert ran == []
    assert state["calls"] >= 1
    # direct_app's REST mock raises AssertionError, which classic routing could
    # swallow, so check that no /rest/asset lookup was even attempted.
    assert app.soar_client.get.call_count == 0

    # The recorded error is per invocation: a later direct invocation recovers.
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(get_es_context=lambda: (ORIGIN, REAL_TOKEN)),
    )
    httpx2_mock.post(DIRECT_ENDPOINT).mock(side_effect=direct_created)
    assert poll(OnESPollParams())
    assert len(ran) == 1


@pytest.mark.httpx2(assert_all_called=False)
def test_handle_does_not_leak_a_failure_into_the_next_call(
    direct_app, simple_action_input, mocker, monkeypatch, httpx2_mock
):
    app = direct_app
    mocker.stop(app.actions_manager.add_result)
    flaky_bridge(monkeypatch, after=(ORIGIN, REAL_TOKEN))
    httpx2_mock.post(DIRECT_ENDPOINT).mock(side_effect=direct_created)

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title="a")

    app.handle(handle_input(simple_action_input))
    assert not app.actions_manager.get_action_results()[-1].get_status()
    app.handle(handle_input(simple_action_input))
    assert app.actions_manager.get_action_results()[-1].get_status()


@pytest.mark.httpx2(assert_all_called=False)
def test_handle_clears_the_recorded_context_error_on_exceptional_exits(
    direct_app, simple_action_input, mocker, monkeypatch, httpx2_mock
):
    from soar_sdk.app import App

    app = direct_app
    mocker.stop(app.actions_manager.add_result)
    flaky_bridge(monkeypatch, after=(ORIGIN, REAL_TOKEN))
    httpx2_mock.post(DIRECT_ENDPOINT).mock(side_effect=direct_created)
    ran = []

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        ran.append(params.access_token)
        yield Finding(rule_title="a")

    # The context failure is captured first, then dispatch raises a distinct error.
    with monkeypatch.context() as patch:
        patch.setattr(
            App,
            "create_soar_client_auth_object",
            staticmethod(lambda data: (_ for _ in ()).throw(RuntimeError("dispatch"))),
        )
        with pytest.raises(RuntimeError, match="dispatch"):
            app.handle(handle_input(simple_action_input))
    # Dispatch and the bridge are restored; a stale recorded error would fail this.
    assert poll(OnESPollParams())
    assert len(ran) == 1
    assert app.actions_manager.get_action_results()[-1].get_summary()["created"] == 1


# ---- initial and retry-time setup failures ------------------------------------


@pytest.mark.parametrize("mode", ["raises", "none-with-placeholder"])
def test_initial_create_time_setup_failure_reports_safely_and_rolls_back(
    direct_app, monkeypatch, httpx2_mock, client_spy, caplog, capsys, mode
):
    bridge = CountingBridge(
        monkeypatch,
        fail_on=2 if mode == "raises" else None,  # probe ok, create fails
        none_on=2 if mode != "raises" else None,
    )
    caplog.set_level(logging.DEBUG)
    run = run_poll(direct_app, ["a"])
    assert run.result.get_summary()["polling_failed"] is True
    assert bridge.calls == 2  # the probe, then the failing create-time acquisition
    assert all(not t.requests for t in bridge.transports)
    assert len(httpx2_mock.calls) == 0
    assert client_spy == []  # no direct client was built before the rejection
    assert "cursor" not in run.state.get_all()  # checkpoint rolled back
    assert not run.state.in_transaction
    assert SECRET not in repr(vars(run.result)) + all_output(caplog, capsys)


@pytest.mark.parametrize("pending", [2, 1], ids=["two-pending", "singleton-pending"])
@pytest.mark.parametrize("mode", ["raises", "none-with-placeholder"])
def test_retry_time_transport_failure_preserves_earlier_rows(
    direct_app, poll_attachments, monkeypatch, httpx2_mock, client_spy, mode, pending
):
    titles = ["a", "b", "c"][: pending + 1]
    script = Script({"a": [201], "b": [503], "c": [503]})
    bridge = CountingBridge(
        monkeypatch,
        fail_on=3 if mode == "raises" else None,
        none_on=3 if mode != "raises" else None,
        handler=script,
    )
    run = run_poll(direct_app, titles, attached=("a",))
    assert run.ok is True  # one success and failed rows report as partial
    assert run.result.get_summary()["status"] == "partial"
    assert run.result.get_summary()["polling_failed"] is False
    assert len(script.attempts) == len(titles)  # no retry POST was sent
    data = rows(run)
    assert data[0]["success"]
    assert data[0]["finding_id"] == "id-a"
    assert [data[i]["error_code"] for i in range(1, len(titles))] == [
        "unavailable"
    ] * pending
    assert associations(poll_attachments) == [
        [{"subject_id": "id-a", "attachment_ids": [poll_attachments.issued[0]]}]
    ]
    assert run.state["cursor"] == 1
    assert not run.state.in_transaction
    assert bridge.calls == 3
    # Only the initial create built a client; the retry built none, direct or gateway.
    assert len(client_spy) == 1
    assert "transport" in client_spy[0]


@pytest.mark.parametrize("mode", ["raises", "none-with-placeholder"])
def test_retry_time_setup_failure_preserves_a_gateway_unknown_row_with_a_success(
    direct_app, poll_attachments, monkeypatch, httpx2_mock, mode
):
    script = Script({"a": [201], "b": [504]})
    bridge = CountingBridge(
        monkeypatch,
        fail_on=3 if mode == "raises" else None,
        none_on=3 if mode != "raises" else None,
        handler=script,
    )
    run = run_poll(direct_app, ["a", "b"], attached=("a",))
    assert run.ok is True
    assert run.result.get_summary()["polling_failed"] is False
    assert bridge.calls == 3  # probe, initial write, then the failing retry setup
    assert len(script.attempts) == 2  # no retry POST
    data = rows(run)
    assert data[0]["finding_id"] == "id-a"
    assert data[1]["error_code"] == "timeout"
    assert data[1]["status_code"] == 504  # the unknown row survives the failed retry
    assert associations(poll_attachments) == [
        [{"subject_id": "id-a", "attachment_ids": [poll_attachments.issued[0]]}]
    ]
    assert run.state["cursor"] == 1
    assert not run.state.in_transaction


def test_retry_time_client_construction_failure_preserves_earlier_rows(
    direct_app, poll_attachments, monkeypatch, httpx2_mock
):
    script = Script({"a": [201], "b": [503]})
    bridge = CountingBridge(monkeypatch, handler=script)
    built = []
    real = httpx2.Client

    class Failing(real):
        def __init__(self, *args, **kwargs):
            built.append(kwargs)
            if len(built) == 2:  # the retry acquired a transport, its client fails
                raise RuntimeError(SECRET)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(httpx2, "Client", Failing)
    run = run_poll(direct_app, ["a", "b"], attached=("a",))
    assert run.ok is True
    assert run.result.get_summary()["polling_failed"] is False
    assert len(script.attempts) == 2  # no retry POST
    data = rows(run)
    assert data[0]["finding_id"] == "id-a"
    assert data[1]["error_code"] == "unavailable"
    probe, initial, retry = bridge.transports
    assert retry.closed == 1  # the acquired retry transport was closed once
    assert retry.requests == []
    assert associations(poll_attachments) == [
        [{"subject_id": "id-a", "attachment_ids": [poll_attachments.issued[0]]}]
    ]
    assert run.state["cursor"] == 1
    assert SECRET not in repr(vars(run.result))


def test_adapter_context_with_a_real_token_is_not_hidden_by_an_available_bridge(
    direct_app, gateway, httpx2_mock, monkeypatch
):
    adapter = "https://adapter.example:8089"
    monkeypatch.setattr(
        direct_app.soar_client,
        "_get_es_finding_context",
        lambda: (adapter, "adapter-token"),
    )
    route = httpx2_mock.post(
        adapter + "/servicesNS/nobody/missioncontrol/public/v2/findings"
    ).mock(side_effect=direct_created)
    run = run_poll(direct_app, ["a"])
    assert run.ok
    token, base_url = run.ran[0]
    assert token.get_secret_value() == "adapter-token"
    assert base_url == adapter
    assert route.calls.last.request.headers["Authorization"] == "Bearer adapter-token"
    assert gateway.calls == 0  # the bridge factory was never consulted
    assert gateway.transports == []


def test_direct_mode_retry_time_context_failure_still_aborts_and_rolls_back(
    direct_app, monkeypatch, httpx2_mock
):
    monkeypatch.setitem(
        sys.modules, "es_poll_api", SimpleNamespace(get_es_context=lambda: None)
    )
    calls = []

    def hook():
        calls.append(True)
        if len(calls) == 3:  # decorator, first bulk call, then the retry call
            raise FindingConfigurationError(CONTEXT_MESSAGE)
        return (ORIGIN, REAL_TOKEN)

    monkeypatch.setattr(direct_app.soar_client, "_get_es_finding_context", hook)
    responses = {"a": 201, "b": 429}

    def respond(request):
        title = json.loads(request.content)["rule_title"]
        if responses[title] == 201:
            return direct_created(request)
        return MockResponse(responses[title])

    httpx2_mock.post(DIRECT_ENDPOINT).mock(side_effect=respond)
    run = run_poll(direct_app, ["a", "b"])
    assert run.result.get_summary()["polling_failed"] is True
    assert run.result.get_data() == []  # no rows were processed
    assert "cursor" not in run.state.get_all()
    assert len(calls) == 3


# ---- attempt history and retry eligibility -----------------------------------


@pytest.mark.parametrize(
    ("steps", "attempts", "success", "code", "status"),
    [
        ([504, 504, 504], 3, False, "timeout", 504),
        ([504, 403], 2, False, "timeout", 504),
        ([504, 503, 503], 3, False, "timeout", 504),
        ([502, 400], 2, False, "timeout", 502),
        ([504, 201], 2, True, None, None),
        ([503, 503, 503], 3, False, "unavailable", 503),
        ([413], 1, False, "validation", 413),
        ([401], 1, False, "authorization", 401),
    ],
)
def test_gateway_attempt_history_and_final_row(
    direct_app, gateway, httpx2_mock, steps, attempts, success, code, status
):
    script = Script({"a": steps})
    gateway.transport_args = {"handler": script}
    run = run_poll(direct_app, ["a"])
    assert run.ok is success
    assert run.result.get_summary()["polling_failed"] is False
    row = rows(run)[0]
    assert len(script.attempts) == attempts
    assert len(set(script.keys("a"))) == 1  # one idempotency key for every attempt
    assert row["success"] is success
    if success:
        assert row["finding_id"] == "id-a"
        assert run.state["cursor"] == 1
    else:
        assert row["error_code"] == code
        assert row["status_code"] == status
        assert run.state.get("cursor") == (1 if code == "validation" else None)


def test_direct_mode_still_reports_the_latest_row(direct_app, monkeypatch, httpx2_mock):
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(get_es_context=lambda: (ORIGIN, REAL_TOKEN)),
    )
    sends = []

    def respond(request):
        sends.append(json.loads(request.content)["source_event_guid"])
        if len(sends) == 1:
            raise httpx2.ReadTimeout("slow")
        return MockResponse(403)

    httpx2_mock.post(DIRECT_ENDPOINT).mock(side_effect=respond)
    run = run_poll(direct_app, ["a"])
    row = rows(run)[0]
    assert len(sends) == 2
    assert len(set(sends)) == 1
    assert row["error_code"] == "authorization"  # direct timeout carries no status


def test_final_unknown_outcome_leaves_attachments_unlinked_and_replayable(
    direct_app, poll_attachments, gateway, httpx2_mock, caplog, capsys
):
    script = Script({"a": [504]})
    gateway.transport_args = {"handler": script}
    caplog.set_level(logging.WARNING)
    run = run_poll(direct_app, ["a"], attached=("a",))
    row = rows(run)[0]
    assert row["error_code"] == "timeout"
    assert row["status_code"] == 504
    assert len(script.attempts) == 3
    # The upload succeeded before the create; only the association was skipped.
    assert poll_attachments.upload_mock.call_count == 1
    assert row["attachments"][0]["success"] is True
    assert row["attachments"][0]["attachment_id"] == poll_attachments.issued[0]
    assert associations(poll_attachments) == []
    assert "cursor" not in run.state
    output = all_output(caplog, capsys)
    assert "error_code=timeout" in output
    assert "status_code=504" in output


def test_post_write_close_failure_keeps_results_attachments_and_checkpoint(
    direct_app, poll_attachments, gateway, httpx2_mock
):
    gateway.transport_args = {
        "close_error": RuntimeError(SECRET),
        "handler": created_for,
    }
    run = run_poll(direct_app, ["a"], attached=("a",))
    assert run.ok
    assert rows(run)[0]["finding_id"] == "id-a"
    assert associations(poll_attachments) == [
        [{"subject_id": "id-a", "attachment_ids": [poll_attachments.issued[0]]}]
    ]
    assert run.state["cursor"] == 1
    assert SECRET not in repr(vars(run.result))


def test_oversized_request_is_attempted_once_and_a_post_execution_413_too(
    direct_app, gateway, httpx2_mock
):
    posts = []
    executed = []

    def handler(request):
        posts.append(len(request.content))
        if len(request.content) > MIB:
            return httpx2.Response(413)  # the modelled local size rejection
        executed.append(request)
        if description["post_execution"]:
            return httpx2.Response(413)  # Relay failure after the write ran
        return created_for(request)

    gateway.transport_args = {"handler": handler}
    description = {"value": "", "post_execution": False}
    state = AssetState(direct_app.actions_manager, "ingest", "1")
    direct_app.asset._ingest_state = state

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title="a", rule_description=description["value"])

    assert poll(OnESPollParams())  # measure the request without padding
    base = posts[-1]
    description["value"] = "x" * (MIB - base)
    assert poll(OnESPollParams())  # exactly at the limit
    assert posts[-1] == MIB
    description["value"] += "x"
    del posts[:]
    assert not poll(OnESPollParams())  # one byte over
    assert posts == [MIB + 1]  # attempted once
    row = outcome(direct_app).get_data()[0]
    assert row["error_code"] == "validation"
    assert row["status_code"] == 413
    # A 413 after the write executed has the same classification and one attempt.
    description["value"] = ""
    description["post_execution"] = True
    del posts[:], executed[:]
    assert not poll(OnESPollParams())
    assert len(posts) == 1
    assert len(executed) == 1
    row = outcome(direct_app).get_data()[0]
    assert row["error_code"] == "validation"
    assert row["status_code"] == 413


# ---- attachments in gateway shape ---------------------------------------------


@pytest.mark.parametrize(
    ("reference", "accepted"),
    [
        (REFERENCE, True),
        (ORIGIN + "/attachment-proxy", True),
        ("https://other.example:8089/servicesNS/nobody/missioncontrol", False),
        ("http://stack.example:8089/servicesNS/nobody/missioncontrol", False),
        ("https://stack.example:9999/servicesNS/nobody/missioncontrol", False),
    ],
)
def test_gateway_poll_uses_only_a_same_origin_attachment_reference_route(
    direct_app, poll_attachments, gateway, httpx2_mock, monkeypatch, reference, accepted
):
    sent = []

    def handler(request):
        sent.append(json.loads(request.content))
        return created_for(request)

    gateway.transport_args = {"handler": handler}
    monkeypatch.setattr(
        sys.modules["es_poll_api"],
        "get_attachment_reference_base_url",
        lambda: reference,
        raising=False,
    )
    run = run_poll(direct_app, ["a"], attached=("a",))
    summary = run.result.get_summary()
    assert summary["created"] == 1
    (payload,) = sent
    if accepted:
        (attachment,) = payload["email"]["attachments"]
        assert attachment["url"].startswith(reference)
        assert poll_attachments.issued[0] in attachment["url"]
        assert summary["attachments_failed"] == 0
    else:
        poll_attachments.bridge.get_upload_targets.assert_not_called()
        assert "attachments" not in payload.get("email", {})
        assert "raw_email_link" not in payload.get("email", {})
        assert summary["attachments_failed"] == 1
        assert summary["status"] == "partial"


def test_deduplicated_replay_links_the_replay_uploads_not_the_stored_references(
    direct_app, poll_attachments, gateway, httpx2_mock, monkeypatch
):
    """The finding keeps its original references; links follow the replay's uploads."""
    stored = {}
    responses = []

    def handler(request):
        payload = json.loads(request.content)
        key = payload["source_event_guid"]
        if key not in stored:
            stored[key] = {
                "finding_id": f"original-{len(stored) + 1}",
                "references": [item["url"] for item in payload["email"]["attachments"]],
            }
        body = {
            "_time": "now",
            "finding_id": stored[key]["finding_id"],
            "email": {
                "attachments": [{"url": url} for url in stored[key]["references"]]
            },
        }
        responses.append(body)
        return httpx2.Response(201, content=json.dumps(body).encode())

    gateway.transport_args = {"handler": handler}
    monkeypatch.setattr(direct_app.soar_client, "get_asset_id", lambda: "asset-1")

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        finding = attached_finding("mail")
        yield finding.model_copy(update={"source_record_id": "mailbox/message-1"})

    assert poll(OnESPollParams())
    assert poll(OnESPollParams(container_count=1))
    first_id, second_id = poll_attachments.issued
    (record,) = stored.values()
    assert record["finding_id"] == "original-1"
    assert len(record["references"]) == 1
    assert first_id in record["references"][0]  # ES persisted the first upload
    assert second_id not in record["references"][0]
    # The replay response carries the first upload's reference, yet the SDK links
    # the replay's own upload receipt: the documented, pre-existing mismatch.
    assert first_id in responses[1]["email"]["attachments"][0]["url"]
    assert second_id not in responses[1]["email"]["attachments"][0]["url"]
    assert associations(poll_attachments) == [
        [{"subject_id": "original-1", "attachment_ids": [first_id]}],
        [{"subject_id": "original-1", "attachment_ids": [second_id]}],
    ]
