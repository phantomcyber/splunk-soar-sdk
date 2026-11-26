import json
import ssl
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Barrier, Event, Lock, Thread

import httpx2
import pytest
from jsonschema import Draft4Validator, FormatChecker
from pydantic import SecretStr, ValidationError
from respx import MockResponse

from soar_sdk.apis._es_findings import _create_es_finding, _create_es_findings_bulk
from soar_sdk.exceptions import (
    ActionFailure,
    FindingAPIError,
    FindingAuthorizationError,
    FindingConfigurationError,
    FindingRateLimitError,
    FindingTimeoutError,
    FindingUnavailableError,
    FindingValidationError,
)
from soar_sdk.models import (
    CreateFindingRequest,
    CreateFindingResponse,
    FindingCreateResult,
)
from soar_sdk.models.es_finding import (
    AdditionalField,
    DrilldownDashboard,
    DrilldownSearch,
    EmailAttachment,
    EmailReporter,
    PhishingEmail,
)

BASE_URL = "https://es.example:8089/servicesNS/nobody/missioncontrol"
ENDPOINT = BASE_URL + "/public/v2/findings"
TOKEN = "execution-only-secret"
CREATED = {"_time": "2026-11-11T12:00:00+00:00", "finding_id": "opaque@@notable@@id"}
MINIMAL = {"rule_title": "Reported phishing", "security_domain": "threat"}


@pytest.fixture
def es_schema():
    return json.loads(
        (Path(__file__).parent / "fixtures/es_findings_openapi.json").read_text()
    )


def validator(es_schema, name):
    return Draft4Validator(
        {**es_schema, "$ref": f"#/components/schemas/{name}"},
        format_checker=FormatChecker(),
    )


def test_minimal_payload_matches_openapi_without_inventing_defaults(es_schema):
    finding = CreateFindingRequest(**MINIMAL)
    assert finding.to_dict() == MINIMAL
    validator(es_schema, "CreateManualFindingRequest").validate(finding.to_dict())
    for required in ("rule_title", "security_domain"):
        with pytest.raises(ValidationError):
            CreateFindingRequest.model_validate(
                {key: value for key, value in MINIMAL.items() if key != required}
            )


def test_complete_payload_matches_openapi(es_schema):
    finding = CreateFindingRequest(
        **MINIMAL,
        rule_description="Review this message",
        risk_object="user@example.com",
        risk_object_type="user",
        risk_score=80,
        status="New",
        urgency="high",
        owner="analyst",
        disposition="disposition:6",
        drilldown_searches=[
            DrilldownSearch(
                name="Events", search="index=mail", earliest="-1d", latest="now"
            )
        ],
        drilldown_dashboards=[
            DrilldownDashboard(
                name="Mail", dashboard="mail_dashboard", tokens=["token1"]
            )
        ],
        annotations={"mitre_attack": ["T1566"]},
        risk_event_count=1.5,
        all_risk_objects=["user@example.com"],
        source=["mail"],
        exclude_map_fields=["user"],
        queue_id="phishing",
        email=PhishingEmail(
            headers={"from": "attacker@example.com", "received": ["mail.example"]},
            body="Suspicious email",
            urls=["https://example.com"],
            attachments=[
                EmailAttachment(
                    filename="evidence.pdf",
                    filesize=20,
                    url="https://files.example/evidence",
                )
            ],
            raw_email_link="https://files.example/raw-email",
            reporter=EmailReporter(
                from_="reporter@example.com",
                to=["security@example.com"],
                cc=[],
                bcc=[],
                subject="Please review",
                message_id="<id@example.com>",
                id="mail-id",
                body="Report",
                date="2026-11-11",
            ),
        ),
        run_threat_analysis=True,
        launch_automation=True,
        automation_rule="phishing",
        finding_source="mail-connector",
        investigation_type="default",
        additional_fields=[
            AdditionalField(name="src", value="192.0.2.1"),
            AdditionalField(),
        ],
    )
    payload = finding.to_dict()
    validator(es_schema, "CreateManualFindingRequest").validate(payload)
    assert payload["email"]["reporter"]["from"] == "reporter@example.com"
    assert payload["drilldown_dashboards"] == [
        {"name": "Mail", "dashboard": "mail_dashboard", "tokens": ["token1"]}
    ]
    assert payload["additional_fields"] == [{"name": "src", "value": "192.0.2.1"}, {}]
    assert set(payload) == set(
        es_schema["components"]["schemas"]["CreateManualFindingRequest"]["properties"]
    )


@pytest.mark.parametrize(
    "patch",
    [
        {"rule_title": None},
        {"security_domain": None},
        {"risk_score": True},
        {"risk_score": float("nan")},
        {"risk_event_count": "2"},
        {"email": {"headers": {"unserializable": object()}}},
        {"rule_title": "\ud800"},
        {"additional_fields": {"src": 123}},
        {"attachment_ids": ["id"]},
        {"drilldown_searches": [{"name": "Incomplete"}]},
        {
            "drilldown_dashboards": [
                {
                    "name": "Mail",
                    "dashboard": "mail",
                    "tokens": [{"name": "x", "value": "y"}],
                }
            ]
        },
        {"email": {"attachments": [{"filename": "x", "filesize": -1}]}},
        {"email": {"attachments": [{"filename": "x", "filesize": 2147483648}]}},
        {"email": {"reporter": {"from": "user@example.com", "to": 123}}},
    ],
)
def test_invalid_payload_is_rejected_without_http(httpx2_mock, patch):
    with pytest.raises(FindingValidationError) as caught:
        _create_es_finding({**MINIMAL, **patch}, base_url=BASE_URL, token=TOKEN)
    assert isinstance(caught.value, ActionFailure)
    assert caught.value.status_code is None
    assert not httpx2_mock.calls


def test_mutated_model_is_revalidated(httpx2_mock):
    finding = CreateFindingRequest(**MINIMAL)
    finding.security_domain = None
    with pytest.raises(FindingValidationError):
        _create_es_finding(finding, base_url=BASE_URL, token=TOKEN)
    assert not httpx2_mock.calls


def test_unencodable_item_does_not_abort_the_batch(
    app_with_action, monkeypatch, httpx2_mock
):
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (BASE_URL, TOKEN))
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    response = api.create_findings_bulk([{**MINIMAL, "rule_title": "\ud800"}, MINIMAL])
    assert response["status"] == "partial"
    assert response["results"][0]["error_code"] == "validation"
    assert response["results"][1]["finding_id"] == CREATED["finding_id"]
    assert route.call_count == 1


@pytest.mark.parametrize("operation", ["create_finding", "create_findings_bulk"])
def test_existing_api_adapts_legacy_payload_without_mutation(
    app_with_action, monkeypatch, httpx2_mock, es_schema, operation
):
    from soar_sdk.models.finding import (
        DrilldownDashboard,
        DrilldownDashboardToken,
        Finding,
        FindingEmail,
        FindingEmailReporter,
    )

    finding = Finding(
        **MINIMAL,
        email=FindingEmail(
            reporter=FindingEmailReporter(
                from_="reporter@example.com",
                to="security@example.com",
                cc="manager@example.com",
                bcc="audit@example.com",
            )
        ),
        additional_fields={"src": "192.0.2.1"},
        drilldown_dashboards=[
            DrilldownDashboard(
                app="search",
                dashboard_id="mail_dashboard",
                name="Mail",
                tokens=[
                    DrilldownDashboardToken(name="form.email", value="$email$"),
                    DrilldownDashboardToken(name="form.filter", value="a=b&c"),
                ],
            )
        ],
    )
    payload = finding.to_dict()
    original = json.loads(json.dumps(payload))
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (BASE_URL, TOKEN))
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    result = getattr(api, operation)(
        payload if operation == "create_finding" else [payload]
    )
    finding_ids = (
        [result["finding_id"]] if operation == "create_finding" else result["findings"]
    )
    assert finding_ids == [CREATED["finding_id"]]
    sent = json.loads(route.calls[0].request.content)
    validator(es_schema, "CreateManualFindingRequest").validate(sent)
    for field in ("to", "cc", "bcc"):
        assert sent["email"]["reporter"][field] == [
            original["email"]["reporter"][field]
        ]
    assert sent["additional_fields"] == [{"name": "src", "value": "192.0.2.1"}]
    assert sent["drilldown_dashboards"] == [
        {
            "name": "Mail",
            "dashboard": "search/mail_dashboard",
            "tokens": ["form.email=$email$", "form.filter=a=b&c"],
        }
    ]
    assert payload == original
    assert finding.to_dict() == original


def test_empty_legacy_additional_fields_and_email_remain_valid(httpx2_mock):
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    _create_es_finding(
        {**MINIMAL, "email": {}, "additional_fields": {}},
        base_url=BASE_URL,
        token=TOKEN,
    )
    assert json.loads(route.calls[0].request.content) == {
        **MINIMAL,
        "email": {},
        "additional_fields": [],
    }


@pytest.mark.parametrize("tokens", [None, []])
def test_legacy_dashboard_optional_tokens(httpx2_mock, tokens):
    payload = {
        **MINIMAL,
        "drilldown_dashboards": [
            {
                "app": "security",
                "dashboard_id": "mail",
                "name": "Mail",
                "tokens": tokens,
            }
        ],
    }
    original = json.loads(json.dumps(payload))
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    _create_es_finding(payload, base_url=BASE_URL, token=TOKEN)
    expected = {"name": "Mail", "dashboard": "security/mail"}
    if tokens is not None:
        expected["tokens"] = tokens
    assert json.loads(route.calls[0].request.content)["drilldown_dashboards"] == [
        expected
    ]
    assert payload == original


@pytest.mark.parametrize(
    "dashboards",
    [
        [],
        [
            {
                "name": "Mail",
                "dashboard": "security/mail",
                "tokens": ["form.user=$user$"],
            }
        ],
    ],
)
def test_es_dashboard_payloads_are_not_rewritten(httpx2_mock, dashboards):
    payload = {**MINIMAL, "drilldown_dashboards": dashboards}
    original = json.loads(json.dumps(payload))
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    _create_es_finding(payload, base_url=BASE_URL, token=TOKEN)
    assert json.loads(route.calls[0].request.content) == original
    assert payload == original


@pytest.mark.parametrize(
    "dashboard",
    [
        None,
        {"app": 1, "dashboard_id": "mail", "name": "Mail"},
        {"app": "search", "dashboard_id": 1, "name": "Mail"},
        {"app": "search", "name": "Mail"},
        *[
            {"app": "search", "dashboard_id": "mail", "name": "Mail", "tokens": tokens}
            for tokens in (
                {},
                [None],
                [{"name": "x"}],
                [{"name": 1, "value": "y"}],
                [{"name": "x", "value": 1}],
                [{"name": "x", "value": "y", "unexpected": "z"}],
            )
        ],
        {"app": "search", "dashboard_id": "mail", "name": "Mail", "unexpected": "x"},
    ],
)
def test_malformed_legacy_dashboards_fail_without_http(httpx2_mock, dashboard):
    payload = {**MINIMAL, "drilldown_dashboards": [dashboard]}
    original = json.loads(json.dumps(payload))
    with pytest.raises(FindingValidationError):
        _create_es_finding(payload, base_url=BASE_URL, token=TOKEN)
    assert not httpx2_mock.calls
    assert payload == original


def test_openapi_model_stays_strict_for_legacy_shapes():
    with pytest.raises(ValidationError):
        CreateFindingRequest(
            **MINIMAL,
            email={
                "reporter": {"from": "user@example.com", "to": "security@example.com"}
            },
        )
    with pytest.raises(ValidationError):
        CreateFindingRequest(**MINIMAL, additional_fields={"src": "host"})
    with pytest.raises(ValidationError):
        CreateFindingRequest(
            **MINIMAL,
            drilldown_dashboards=[
                {"name": "Classic", "app": "search", "dashboard_id": "id"}
            ],
        )


@pytest.mark.parametrize("operation", ["create_finding", "create_findings_bulk"])
def test_classic_proxy_receives_original_legacy_payload(
    app_with_action, mocker, operation
):
    payload = {
        "rule_title": "Legacy",
        "email": {
            "reporter": {"from": "user@example.com", "to": "security@example.com"}
        },
        "additional_fields": {"src": "host"},
        "drilldown_dashboards": [
            {
                "app": "search",
                "dashboard_id": "mail_dashboard",
                "name": "Mail",
                "tokens": [{"name": "form.email", "value": "$email$"}],
            }
        ],
    }
    original = json.loads(json.dumps(payload))
    post = mocker.patch.object(app_with_action.soar_client, "post")
    response = post.return_value.json.return_value
    assert (
        getattr(app_with_action.soar_client, operation)(
            payload if operation == "create_finding" else [payload]
        )
        is response
    )
    assert post.call_args.kwargs["json"] == (
        original if operation == "create_finding" else [original]
    )
    assert payload == original


@pytest.mark.parametrize(
    "base_url",
    [BASE_URL, BASE_URL + "/", "https://es.example:8089", "https://es.example:8089/"],
)
@pytest.mark.parametrize("secret", [TOKEN, SecretStr(TOKEN)])
def test_create_uses_existing_api_and_separate_auth(
    app_with_action, httpx2_mock, monkeypatch, base_url, secret
):
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (base_url, secret))
    assert api.create_finding(CreateFindingRequest(**MINIMAL).to_dict()) == CREATED
    request = route.calls[0].request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert "Cookie" not in request.headers
    assert "ph-auth-token" not in request.headers
    assert json.loads(request.content) == MINIMAL
    assert request.extensions["timeout"]["read"] == 30.0
    assert TOKEN not in repr(vars(api))


def test_explicit_timeout_and_false_values_are_preserved(httpx2_mock):
    route = httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    _create_es_finding(
        {**MINIMAL, "launch_automation": False, "run_threat_analysis": False},
        base_url=BASE_URL,
        token=TOKEN,
        timeout=2.5,
    )
    request = route.calls[0].request
    assert request.extensions["timeout"]["read"] == 2.5
    assert json.loads(request.content)["run_threat_analysis"] is False
    assert json.loads(request.content)["launch_automation"] is False


@pytest.mark.parametrize(
    "changes",
    [
        {"base_url": "es.example"},
        {"base_url": "ftp://es.example"},
        {"base_url": "https://user:password@es.example"},
        {"base_url": "https://es.example?token=secret"},
        {"base_url": "https://es.example/#fragment"},
        {"base_url": "https://[invalid"},
        {"base_url": None},
        {"base_url": f"https://es.example/{TOKEN}"},
        {"token": ""},
        {"token": None},
        {"token": "token\n"},
        {"token": "non-ascii-é"},
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": None},
        {"timeout": float("inf")},
    ],
)
def test_invalid_connection_configuration_does_not_send_request(httpx2_mock, changes):
    with pytest.raises(FindingConfigurationError):
        _create_es_finding(MINIMAL, **{"base_url": BASE_URL, "token": TOKEN, **changes})
    assert not httpx2_mock.calls


@pytest.mark.parametrize(
    "status, exception, code",
    [
        (400, FindingValidationError, "validation"),
        (401, FindingAuthorizationError, "authorization"),
        (403, FindingAuthorizationError, "authorization"),
        (404, FindingValidationError, "validation"),
        (409, FindingValidationError, "validation"),
        (422, FindingValidationError, "validation"),
        (429, FindingRateLimitError, "rate_limit"),
        (500, FindingUnavailableError, "unavailable"),
        (502, FindingUnavailableError, "unavailable"),
        (503, FindingUnavailableError, "unavailable"),
        (200, FindingAPIError, "response"),
        (202, FindingAPIError, "response"),
        (302, FindingAPIError, "response"),
        (307, FindingAPIError, "response"),
    ],
)
def test_status_mapping_does_not_retry_redirect_or_expose_response(
    httpx2_mock, caplog, status, exception, code
):
    caplog.set_level("DEBUG")
    route = httpx2_mock.post(ENDPOINT).respond(
        status,
        text=f"upstream echoed {TOKEN}",
        headers={"Location": "https://elsewhere.example"},
    )
    with pytest.raises(exception) as caught:
        _create_es_finding(MINIMAL, base_url=BASE_URL, token=TOKEN)
    assert caught.value.error_code == code
    assert caught.value.status_code == status
    assert route.call_count == 1
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert TOKEN not in "".join(traceback.format_exception(caught.value))
    assert TOKEN not in caplog.text


@pytest.mark.parametrize(
    "error_type, exception",
    [
        (httpx2.ReadTimeout, FindingTimeoutError),
        (httpx2.ConnectTimeout, FindingTimeoutError),
        (httpx2.ConnectError, FindingUnavailableError),
        (httpx2.RemoteProtocolError, FindingUnavailableError),
    ],
)
def test_transport_exceptions_are_not_retained(
    httpx2_mock, caplog, error_type, exception
):
    caplog.set_level("DEBUG")
    route = httpx2_mock.post(ENDPOINT).mock(
        side_effect=error_type(f"transport echoed {TOKEN}")
    )
    with pytest.raises(exception) as caught:
        _create_es_finding(MINIMAL, base_url=BASE_URL, token=TOKEN)
    assert route.call_count == 1
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert TOKEN not in repr(vars(caught.value))
    assert TOKEN not in "".join(traceback.format_exception(caught.value))
    assert TOKEN not in caplog.text


@pytest.mark.parametrize(
    "ssl_error, verify_code, reason",
    [
        (ssl.SSLCertVerificationError, 18, "tls_self_signed_cert"),
        (ssl.SSLCertVerificationError, 19, "tls_self_signed_cert_in_chain"),
        (ssl.SSLCertVerificationError, 62, "tls_certificate_verification_failed"),
        (ssl.SSLCertVerificationError, None, "tls_certificate_verification_failed"),
        (ssl.SSLError, None, "tls_error"),
    ],
)
def test_tls_error_exposes_only_safe_reason(mocker, ssl_error, verify_code, reason):
    def fail(_client, _request):
        error = ssl_error(TOKEN)
        if verify_code is not None:
            error.verify_code = verify_code
        try:
            raise error
        except ssl.SSLError:
            raise httpx2.ConnectError(TOKEN) from None

    send = mocker.patch.object(httpx2.Client, "send", autospec=True, side_effect=fail)
    with pytest.raises(FindingUnavailableError) as caught:
        _create_es_finding(MINIMAL, base_url=BASE_URL, token=TOKEN)
    send.assert_called_once()
    assert caught.value.transport_reason == reason
    assert caught.value.status_code is None
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None
    assert TOKEN not in repr(vars(caught.value))


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"finding_id": "id"},
        {"_time": "now"},
        {"created_time": "now", "finding_id": "id"},
        {**CREATED, "finding_id": 123},
        {**CREATED, "finding_id": " "},
        {**CREATED, "risk_score": 2},
        {**CREATED, "finding_id": TOKEN},
    ],
)
def test_invalid_or_credential_echoing_success_is_rejected(httpx2_mock, body):
    httpx2_mock.post(ENDPOINT).respond(201, json=body)
    with pytest.raises(
        FindingAPIError, match="Invalid ES finding creation response"
    ) as caught:
        _create_es_finding(MINIMAL, base_url=BASE_URL, token=TOKEN)
    assert caught.value.__context__ is None
    assert TOKEN not in str(caught.value)


def test_invalid_json_is_rejected(httpx2_mock):
    httpx2_mock.post(ENDPOINT).respond(201, text="<html>not JSON</html>")
    with pytest.raises(FindingAPIError):
        _create_es_finding(MINIMAL, base_url=BASE_URL, token=TOKEN)


def test_only_id_is_returned_and_extra_response_fields_are_ignored(httpx2_mock, caplog):
    caplog.set_level("DEBUG")
    httpx2_mock.post(ENDPOINT).respond(201, json={**CREATED, "unexpected": TOKEN})
    result = _create_es_finding(MINIMAL, base_url=BASE_URL, token=TOKEN)
    assert result == CREATED
    assert TOKEN not in json.dumps(result)
    assert TOKEN not in caplog.text


def test_response_model_matches_schema(es_schema):
    payload = {
        **CREATED,
        "risk_object": "user",
        "risk_object_type": "user",
        "risk_score": "90.0",
        "creator": "analyst",
        "status": "1",
        "urgency": "high",
        "disposition": "6",
        "owner_realname": "Analyst",
        "info_max_time": "now",
        "drilldown_searches": [{}],
        "drilldown_dashboards": [{}],
        "queue_id": "phishing",
        "finding_source": "mail",
        "investigation_type": "default",
        "run_threat_analysis": False,
        "launch_automation": False,
        "automation_rule": "rule",
        "email": {"body": "reported"},
    }
    validator(es_schema, "CreateManualFindingResponse").validate(payload)
    response = CreateFindingResponse.model_validate(payload)
    assert response.created_time == CREATED["_time"]
    assert response.model_dump(by_alias=True, exclude_none=True) == payload
    assert set(payload) == set(
        es_schema["components"]["schemas"]["CreateManualFindingResponse"]["properties"]
    )


def test_existing_bulk_api_has_ordered_results_and_opaque_ids(
    app_with_action, monkeypatch, httpx2_mock
):
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (BASE_URL, TOKEN))

    def respond(request):
        title = json.loads(request.content)["rule_title"]
        if title == "forbidden":
            return MockResponse(403, text=TOKEN)
        return MockResponse(
            201, json={**CREATED, "finding_id": f"{title}@@notable@@id"}
        )

    route = httpx2_mock.post(ENDPOINT).mock(side_effect=respond)
    response = api.create_findings_bulk(
        [
            {**MINIMAL, "rule_title": title} if title else {}
            for title in ("first", "forbidden", None, "third")
        ]
    )
    results = response["results"]
    assert [r["index"] for r in results] == [0, 1, 2, 3]
    assert [r["success"] for r in results] == [True, False, False, True]
    assert [r.get("error_code") for r in results] == [
        None,
        "authorization",
        "validation",
        None,
    ]
    assert [r.get("finding_id") for r in results] == [
        "first@@notable@@id",
        None,
        None,
        "third@@notable@@id",
    ]
    assert response["status"] == "partial"
    assert response["created"] == 2
    assert response["failed"] == 2
    assert response["findings"] == ["first@@notable@@id", "third@@notable@@id"]
    assert response["container_ids"] == []
    assert response["errors"] == [
        {
            "index": 1,
            "error": "ES authorization failed.",
            "error_code": "authorization",
            "status_code": 403,
        },
        {
            "index": 2,
            "error": "Invalid ES finding payload.",
            "error_code": "validation",
            "status_code": None,
        },
    ]
    assert route.call_count == 3
    assert TOKEN not in repr(response)
    assert TOKEN not in json.dumps(response)


def test_direct_bulk_bounds_concurrency_and_preserves_input_order(mocker):
    lock = Lock()
    workers_ready = Barrier(5, timeout=5)
    later_finished = Event()
    active = peak = 0
    completed = []

    def create(finding, *, base_url, token, client, transport):
        nonlocal active, peak
        # The pooled client owns any runtime transport for the whole batch.
        assert transport is None
        index = finding["index"]
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            if index < 5:
                workers_ready.wait()
            if index == 0:
                assert later_finished.wait(timeout=5)
            with lock:
                completed.append(index)
            if index == 1:
                later_finished.set()
            return {"finding_id": str(index)}
        finally:
            with lock:
                active -= 1

    mocker.patch("soar_sdk.apis._es_findings._create_es_finding", side_effect=create)
    result = _create_es_findings_bulk(
        [{"index": index} for index in range(9)], base_url=BASE_URL, token=TOKEN
    )
    assert peak == 5
    assert completed.index(1) < completed.index(0)
    assert result["findings"] == [str(index) for index in range(9)]
    assert [item["index"] for item in result["results"]] == list(range(9))


def test_direct_bulk_interrupt_cancels_pending_requests_without_waiting(mocker):
    pool = mocker.patch("soar_sdk.apis._es_findings.ThreadPoolExecutor").return_value
    client = mocker.patch("soar_sdk.apis._es_findings.httpx2.Client").return_value
    cleanup = mocker.patch("soar_sdk.apis._es_findings.Thread")
    pool.map.side_effect = KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _create_es_findings_bulk([MINIMAL, MINIMAL], base_url=BASE_URL, token=TOKEN)

    pool.shutdown.assert_called_once_with(wait=False, cancel_futures=True)
    cleanup.return_value.start.assert_called_once_with()
    client.close.assert_not_called()
    cleanup.call_args.kwargs["target"]()
    assert pool.shutdown.call_args_list == [
        mocker.call(wait=False, cancel_futures=True),
        mocker.call(),
    ]
    client.close.assert_called_once_with()


def test_direct_bulk_uses_one_client_and_does_not_replay_response_cookies(mocker):
    client_class = httpx2.Client
    used_clients = []

    def respond(request):
        assert request.headers["Authorization"] == f"Bearer {TOKEN}"
        assert "Cookie" not in request.headers
        assert request.extensions["timeout"]["read"] == 30.0
        return httpx2.Response(
            201, json=CREATED, headers={"Set-Cookie": "server=value"}
        )

    def client_factory(**kwargs):
        # Without a runtime transport the pool keeps httpx2's own connection.
        assert kwargs.pop("transport") is None
        client = client_class(transport=httpx2.MockTransport(respond), **kwargs)
        used_clients.append(client)
        return client

    factory = mocker.patch(
        "soar_sdk.apis._es_findings.httpx2.Client", side_effect=client_factory
    )
    result = _create_es_findings_bulk([MINIMAL] * 12, base_url=BASE_URL, token=TOKEN)

    assert result["created"] == 12
    factory.assert_called_once()
    limits = factory.call_args.kwargs["limits"]
    assert limits.max_connections == limits.max_keepalive_connections == 5
    assert used_clients[0].is_closed


def test_direct_bulk_reuses_tcp_connections():
    connections = set()
    lock = Lock()
    first_requests = Barrier(5, timeout=5)

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            with lock:
                first_on_connection = self.client_address not in connections
                connections.add(self.client_address)
            if first_on_connection:
                first_requests.wait()
            body = json.dumps(CREATED).encode()
            self.send_response(201)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            result = _create_es_findings_bulk(
                [MINIMAL] * 12,
                base_url=f"http://127.0.0.1:{server.server_port}",
                token=TOKEN,
            )
        finally:
            server.shutdown()
            thread.join()

    assert result["created"] == 12
    assert len(connections) == 5


@pytest.mark.parametrize(
    "findings, expected_status, expected_created",
    [
        ([], "success", 0),
        ([MINIMAL], "success", 1),
        ([{}], "error", 0),
    ],
)
def test_direct_bulk_empty_success_and_failure(
    app_with_action,
    monkeypatch,
    httpx2_mock,
    findings,
    expected_status,
    expected_created,
):
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (BASE_URL, TOKEN))
    if expected_created:
        httpx2_mock.post(ENDPOINT).respond(201, json=CREATED)
    result = api.create_findings_bulk(findings)
    assert result["status"] == expected_status
    assert result["created"] == expected_created
    assert len(result["results"]) == len(findings)
    assert not FindingCreateResult(index=0, error_code="validation").success


@pytest.mark.parametrize("container_ids", [[], [42], [None]])
def test_direct_bulk_rejects_classic_container_ids(
    app_with_action, monkeypatch, httpx2_mock, container_ids
):
    api = app_with_action.soar_client
    monkeypatch.setattr(api, "_get_es_finding_context", lambda: (BASE_URL, TOKEN))
    with pytest.raises(FindingConfigurationError, match="container IDs"):
        api.create_findings_bulk([MINIMAL], container_ids=container_ids)
    assert not httpx2_mock.calls


@pytest.mark.parametrize("operation", ["create_finding", "create_findings_bulk"])
def test_context_failure_never_falls_back_to_classic(
    app_with_action, mocker, operation
):
    api = app_with_action.soar_client
    mocker.patch.object(
        api,
        "_get_es_finding_context",
        side_effect=FindingConfigurationError("Execution credentials unavailable."),
    )
    post = mocker.patch.object(api, "post")
    with pytest.raises(FindingConfigurationError):
        getattr(api, operation)(MINIMAL if operation == "create_finding" else [MINIMAL])
    post.assert_not_called()


def test_context_is_resolved_per_operation_without_cached_credentials(
    app_with_action, mocker, httpx2_mock
):
    api = app_with_action.soar_client
    context = mocker.patch.object(
        api,
        "_get_es_finding_context",
        side_effect=[(BASE_URL, "first-token"), (BASE_URL, "second-token")],
    )
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={**CREATED, "risk_score": "90"}
    )
    assert api.create_finding(MINIMAL) == {**CREATED, "risk_score": "90"}
    assert api.create_finding(MINIMAL) == {**CREATED, "risk_score": "90"}
    assert context.call_count == 2
    assert [call.request.headers["Authorization"] for call in route.calls] == [
        "Bearer first-token",
        "Bearer second-token",
    ]
    assert "Authorization" not in api.client.headers


def test_direct_bulk_retains_existing_limit(app_with_action, mocker, httpx2_mock):
    api = app_with_action.soar_client
    context = mocker.patch.object(
        api, "_get_es_finding_context", return_value=(BASE_URL, TOKEN)
    )
    with pytest.raises(ValueError, match="Maximum 25"):
        api.create_findings_bulk([MINIMAL] * 26)
    context.assert_not_called()
    assert not httpx2_mock.calls


@pytest.mark.parametrize(
    "body", [{**CREATED, "_time": TOKEN}, {**CREATED, "email": {"body": TOKEN}}]
)
def test_token_in_known_success_fields_is_rejected(httpx2_mock, body):
    httpx2_mock.post(ENDPOINT).respond(201, json=body)
    with pytest.raises(FindingAPIError):
        _create_es_finding(MINIMAL, base_url=BASE_URL, token=TOKEN)
