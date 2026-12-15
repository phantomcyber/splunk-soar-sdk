import json
import ssl
import sys
import traceback
from collections.abc import AsyncGenerator, Generator
from types import SimpleNamespace
from uuid import UUID

import httpx2
import pytest
from pydantic import SecretStr, ValidationError
from respx import MockResponse

from soar_sdk.apis._es_findings import _get_runtime_es_context
from soar_sdk.asset_state import AssetState
from soar_sdk.decorators._es_poll import _poll_error_details
from soar_sdk.exceptions import (
    ActionFailure,
    FindingAPIError,
    FindingConfigurationError,
    FindingValidationError,
)
from soar_sdk.models.finding import Finding
from soar_sdk.params import OnESPollParams

URL = "https://es.example:8089"
ENDPOINT = URL + "/servicesNS/nobody/missioncontrol/public/v2/findings"
TOKEN = "private-runtime-secret"


@pytest.fixture
def direct_app(app_with_action, monkeypatch, mocker):
    app = app_with_action
    mocker.patch("soar_sdk.decorators._es_poll.sleep")
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(get_es_context=lambda: (URL, TOKEN)),
    )
    app._es_ingest_config = {"es_security_domain": "threat"}
    app.asset._ingest_state = None
    mocker.patch.object(
        app.soar_client, "get", side_effect=AssertionError("SOAR REST called")
    )
    mocker.patch.object(
        app.actions_manager,
        "save_container",
        side_effect=AssertionError("SOAR container called"),
    )
    mocker.patch.object(app.actions_manager, "add_result")
    return app


def outcome(app):
    return app.actions_manager.add_result.call_args.args[0]


def test_create_finding_accepts_explicit_replay_key(direct_app, httpx2_mock):
    key = UUID("fea4847f-c832-433e-baaa-d137c5d05884")
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={"finding_id": "existing", "_time": "now"}
    )
    finding = Finding(rule_title="replayed", security_domain="threat").to_dict()
    response = direct_app.soar_client.create_finding(finding, idempotency_key=key)
    assert response["finding_id"] == "existing"
    request = route.calls[0].request
    assert json.loads(request.content)["source_event_guid"] == str(key)
    assert "Idempotency-Key" not in request.headers

    for options in ({}, {"idempotency_key": key}):
        direct_app.soar_client.create_finding(
            {**finding, "source_event_guid": str(key)}, **options
        )
    assert all(
        json.loads(call.request.content)["source_event_guid"] == str(key)
        for call in route.calls
    )

    with pytest.raises(FindingConfigurationError, match="must match"):
        direct_app.soar_client.create_finding(
            {**finding, "source_event_guid": str(UUID(int=1))}, idempotency_key=key
        )
    with pytest.raises(FindingValidationError, match="Invalid ES finding payload"):
        direct_app.soar_client.create_finding(
            {**finding, "source_event_guid": "invalid"}
        )
    assert route.call_count == 3

    with pytest.raises(FindingConfigurationError, match="must be a UUID"):
        direct_app.soar_client.create_finding(finding, idempotency_key=str(key))


def test_parallel_bulk_keeps_each_idempotency_key_with_its_finding(
    direct_app, httpx2_mock
):
    titles = ["first", "unkeyed", "last"]
    keys = [UUID(int=1), None, UUID(int=3)]

    def create(request):
        title = json.loads(request.content)["rule_title"]
        return MockResponse(201, json={"_time": "now", "finding_id": title})

    route = httpx2_mock.post(ENDPOINT).mock(side_effect=create)
    result = direct_app.soar_client.create_findings_bulk(
        [
            Finding(rule_title=title, security_domain="threat").to_dict()
            for title in titles
        ],
        idempotency_keys=keys,
    )

    assert result["findings"] == titles
    assert route.call_count == len(titles)
    assert {
        payload["rule_title"]: payload.get("source_event_guid")
        for payload in (json.loads(call.request.content) for call in route.calls)
    } == {"first": str(keys[0]), "unkeyed": None, "last": str(keys[2])}


def test_create_finding_keys_require_direct_es_and_match_batch_length(
    app_with_action, mocker
):
    client = app_with_action.soar_client
    mocker.patch.object(client, "_get_es_finding_context", return_value=None)
    key = UUID("fea4847f-c832-433e-baaa-d137c5d05884")
    finding = Finding(rule_title="replayed").to_dict()
    with pytest.raises(FindingConfigurationError, match="requires direct ES"):
        client.create_finding(finding, idempotency_key=key)
    with pytest.raises(FindingConfigurationError, match="requires direct ES"):
        client.create_findings_bulk([finding], idempotency_keys=[key])
    with pytest.raises(ValueError, match="one idempotency key per finding"):
        client.create_findings_bulk([finding], idempotency_keys=[])


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {"identifier": "on_es_poll", "config": None},
        {"identifier": "on_es_poll", "config": None, "parameters": []},
        {"identifier": "on_es_poll", "config": None, "parameters": [None]},
    ],
)
def test_app_handle_retains_input_validation(direct_app, raw):
    with pytest.raises(ValidationError):
        direct_app.handle(json.dumps(raw))


def test_app_handle_preserves_es_settings_and_returns_ids(
    direct_app, simple_action_input, httpx2_mock, mocker
):
    app = direct_app
    mocker.stop(app.actions_manager.add_result)
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={"_time": "now", "finding_id": "through-handle"}
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        assert params.access_token.get_secret_value() == TOKEN
        yield Finding(rule_title="through-handle")

    raw = simple_action_input.model_dump()
    raw["identifier"] = "on_es_poll"
    raw["action"] = "on es poll"
    raw["parameters"] = [{}]
    raw["config"]["ingest"] = {"es_security_domain": "threat", "es_urgency": "high"}
    returned = app.handle(json.dumps(raw))
    result = app.actions_manager.get_action_results()[-1]
    assert result.get_status()
    assert result.get_data()[0]["finding_id"] == "through-handle"
    assert json.loads(route.calls[0].request.content)["urgency"] == "high"
    assert TOKEN not in returned
    assert "access_token" not in returned
    assert app._raw_asset_config.get("ingest") is None


@pytest.mark.parametrize("asset_defaults", [False, True])
def test_polling_parameters_supply_es_settings(
    direct_app, simple_action_input, httpx2_mock, mocker, asset_defaults
):
    app = direct_app
    mocker.stop(app.actions_manager.add_result)
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={"_time": "now", "finding_id": "polling-settings"}
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title="polling settings")

    settings = {
        "es_security_domain": "threat",
        "es_urgency": "high",
        "es_investigation_type": "default",
        "es_drilldown_searches": [],
        "es_drilldown_dashboards": [],
        "es_run_threat_analysis": False,
        "es_launch_automation": False,
    }
    raw = simple_action_input.model_dump()
    raw.update(identifier="on_es_poll", action="on es poll", parameters=[settings])
    if asset_defaults:
        raw["config"]["ingest"] = {
            "es_security_domain": "endpoint",
            "es_run_threat_analysis": True,
            "es_launch_automation": True,
        }
    app.handle(json.dumps(raw))
    result = app.actions_manager.get_action_results()[-1]
    assert result.get_status()
    payload = json.loads(route.calls[0].request.content)
    assert all(
        payload[key.removeprefix("es_")] == value for key, value in settings.items()
    )
    assert app._raw_asset_config.get("ingest") is None


@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.parametrize(
    "count, limit, expected", [(0, None, 0), (1, None, 1), (28, None, 28), (3, 1, 1)]
)
def test_poll_creates_findings_without_soar_calls(
    direct_app, httpx2_mock, count, limit, expected
):
    app = direct_app
    seen = []
    closed = []

    def respond(request):
        payload = json.loads(request.content)
        seen.append(payload)
        index = int(payload["rule_title"].removeprefix("mail-"))
        return MockResponse(
            201, json={"_time": "now", "finding_id": f"finding-{index + 1}"}
        )

    route = httpx2_mock.post(ENDPOINT).mock(side_effect=respond)

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        assert params.base_url == URL
        assert params.access_token.get_secret_value() == TOKEN
        assert TOKEN not in repr(params)
        assert "base_url" not in params.model_dump()
        assert "access_token" not in params.model_dump()
        try:
            for index in range(count):
                assert (yield Finding(rule_title=f"mail-{index}")) is None
        finally:
            closed.append(True)

    params = (
        OnESPollParams() if limit is None else OnESPollParams(container_count=limit)
    )
    assert poll(params)
    result = outcome(app)
    assert result.get_summary()["created"] == expected
    assert result.get_summary()["status"] == "success"
    assert route.call_count == expected
    assert [entry["finding_id"] for entry in result.get_data()] == [
        f"finding-{i + 1}" for i in range(expected)
    ]
    assert [entry["index"] for entry in result.get_data()] == list(range(expected))
    assert all(payload["security_domain"] == "threat" for payload in seen)
    assert closed == [True]
    assert params.base_url is None
    assert params.access_token is None
    assert TOKEN not in repr(vars(result))
    assert not {"base_url", "access_token"} & OnESPollParams._to_json_schema().keys()
    assert (
        not {"base_url", "access_token"}
        & OnESPollParams.model_json_schema()["properties"].keys()
    )


def test_async_poll_uses_same_direct_transport(direct_app, httpx2_mock, monkeypatch):
    app = direct_app
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(get_es_context=lambda: (URL, SecretStr(TOKEN))),
    )
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={"_time": "now", "finding_id": "async-id"}
    )
    closed = []

    @app.on_es_poll()
    async def poll(params: OnESPollParams) -> AsyncGenerator[Finding, int | None]:
        try:
            yield Finding(
                rule_title="async", security_domain="identity", urgency="high"
            )
        finally:
            closed.append(True)

    assert poll(OnESPollParams())
    assert outcome(app).get_data()[0]["finding_id"] == "async-id"
    assert json.loads(route.calls[0].request.content)["security_domain"] == "identity"
    assert closed == [True]


def test_direct_poll_preserves_explicit_analysis_and_automation_flags(
    direct_app, httpx2_mock
):
    from soar_sdk.models.finding import FindingEmail

    app = direct_app
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={"_time": "now", "finding_id": "flagged"}
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(
            rule_title="explicit",
            run_threat_analysis=True,
            launch_automation=True,
            automation_rule="playbook",
            email=FindingEmail(raw_email_link="https://files.example/raw"),
        )

    assert poll(OnESPollParams())
    payload = json.loads(route.calls[0].request.content)
    assert payload["run_threat_analysis"] is True
    assert payload["launch_automation"] is True


@pytest.mark.parametrize("transport", ["classic", "direct"])
@pytest.mark.parametrize("explicit_source", [None, "authored source", ""])
@pytest.mark.parametrize(
    "app_name, asset_name, expected_default",
    [
        ("mail", "production mailbox", "mail - production mailbox"),
        ("mail", "", "mail"),
        ("", "production mailbox", "production mailbox"),
        ("", "", None),
        ("mail", None, "mail"),
    ],
)
def test_finding_source_parity_through_runtime_input(
    direct_app,
    simple_action_input,
    mocker,
    transport,
    explicit_source,
    app_name,
    asset_name,
    expected_default,
):
    app = direct_app
    app.app_meta_info["name"] = app_name
    if transport == "classic":
        mocker.patch.object(
            app.soar_client, "_get_es_finding_context", return_value=None
        )

        def get(endpoint, **kwargs):
            if endpoint == "/rest/system_info":
                return SimpleNamespace(
                    json=lambda: {"base_url": "https://soar.example"}
                )
            return SimpleNamespace(
                json=lambda: {
                    "name": asset_name or "",
                    "configuration": {"ingest": {"es_security_domain": "threat"}},
                }
            )

        mocker.patch.object(app.soar_client, "get", side_effect=get)
    created = mocker.patch.object(
        app.soar_client,
        "create_findings_bulk",
        return_value={
            "status": "success",
            "created": 1,
            "failed": 0,
            "findings": ["created"],
            "container_ids": [],
            "errors": [],
            "results": [{"index": 0, "success": True, "finding_id": "created"}],
        },
    )
    mocker.stop(app.actions_manager.add_result)

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title="mail", finding_source=explicit_source)

    raw = simple_action_input.model_dump()
    raw.update(
        identifier="on_es_poll",
        action="on es poll",
        parameters=[{"es_security_domain": "threat"}],
    )
    if asset_name is None:
        raw.pop("asset_name", None)
    else:
        raw["asset_name"] = asset_name
    app.handle(json.dumps(raw))
    assert app.actions_manager.get_action_results()[-1].get_status()
    assert created.call_args.args[0][0].get("finding_source") == (
        expected_default if explicit_source is None else explicit_source
    )
    assert "asset_name" not in app._raw_asset_config


def _configure_poll_transport(app, mocker, transport, ingest):
    app._es_ingest_config = ingest
    if transport == "classic":
        mocker.patch.object(
            app.soar_client, "_get_es_finding_context", return_value=None
        )

        def get(endpoint, **kwargs):
            if endpoint == "/rest/system_info":
                return SimpleNamespace(
                    json=lambda: {"base_url": "https://soar.example"}
                )
            return SimpleNamespace(
                json=lambda: {
                    "name": app._asset_name,
                    "configuration": {"ingest": ingest},
                }
            )

        mocker.patch.object(app.soar_client, "get", side_effect=get)


@pytest.mark.parametrize("transport", ["classic", "direct"])
@pytest.mark.parametrize("mode", ["omitted", "explicit", "empty", "enabled"])
def test_polling_default_precedence_matches_across_transports(
    direct_app, mocker, transport, mode
):
    from soar_sdk.models.finding import FindingEmail

    app = direct_app
    app._asset_name = "mailbox"
    defaults = {
        "security_domain": "threat",
        "urgency": "high",
        "investigation_type": "default",
        "drilldown_searches": [
            {
                "name": "Search",
                "search": "index=mail",
                "earliest": "-24h",
                "latest": "now",
            }
        ],
        "drilldown_dashboards": [
            {"app": "search", "dashboard_id": "overview", "name": "Overview"}
        ],
        "run_threat_analysis": mode != "enabled",
        "launch_automation": mode != "enabled",
    }
    _configure_poll_transport(
        app, mocker, transport, {"es_" + key: value for key, value in defaults.items()}
    )
    explicit = {}
    if mode in {"explicit", "empty"}:
        explicit = {
            "security_domain": "identity",
            "urgency": "low" if mode == "explicit" else "",
            "investigation_type": "authored" if mode == "explicit" else "",
            "drilldown_searches": [],
            "drilldown_dashboards": [],
        }
    elif mode == "enabled":
        explicit = {"run_threat_analysis": True, "launch_automation": True}
    finding = Finding(
        rule_title="mail",
        automation_rule="playbook",
        email=FindingEmail(raw_email_link="https://files.example/ready"),
        **explicit,
    )
    created = mocker.patch.object(
        app.soar_client,
        "create_findings_bulk",
        return_value={
            "status": "success",
            "created": 1,
            "failed": 0,
            "errors": [],
            "results": [{"index": 0, "success": True, "finding_id": "created"}],
        },
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield finding

    assert poll(OnESPollParams())
    payload = created.call_args.args[0][0]
    assert all(
        payload[field] == value for field, value in {**defaults, **explicit}.items()
    )
    assert payload["finding_source"] == "test_app - mailbox"


@pytest.mark.parametrize("transport", ["classic", "direct"])
def test_uploaded_email_metadata_and_raw_selection_match_across_transports(
    direct_app, poll_attachments, mocker, transport
):
    from soar_sdk.models.finding import FindingEmail

    app = direct_app
    _configure_poll_transport(app, mocker, transport, {"es_security_domain": "threat"})
    names = ("first.eml", "document.pdf", "last.eml", "failed.eml")
    finding = attached_finding(names=names)
    finding.attachments[1].is_raw_email = False
    finding.email = FindingEmail(
        body="body", raw_email_link="https://files.example/old"
    )
    if transport == "classic":
        mocker.patch.object(
            app.actions_manager, "save_container", return_value=(True, "ok", 99)
        )

        def upload(container_id, data, name):
            if name == "failed.eml":
                raise RuntimeError("Upload failed")
            return "vault-" + name

        vault = SimpleNamespace(create_attachment=mocker.Mock(side_effect=upload))
        mocker.patch.object(
            type(app.soar_client),
            "vault",
            new_callable=lambda: property(lambda self: vault),
        )
    created = mocker.patch.object(
        app.soar_client,
        "create_findings_bulk",
        return_value={
            "status": "success",
            "created": 1,
            "failed": 0,
            "errors": [],
            "results": [{"index": 0, "success": True, "finding_id": "created"}],
        },
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield finding

    assert poll(OnESPollParams())
    email = created.call_args.args[0][0]["email"]
    references = (
        [
            "https://soar.example/rest/download_attachment?vault_id=vault-" + name
            for name in names[:3]
        ]
        if transport == "classic"
        else [
            URL + "/attachment-proxy?attachment_id=" + identifier
            for identifier in poll_attachments.issued[:3]
        ]
    )
    assert email["attachments"] == [
        {"filename": name, "filesize": len(b"private-file-contents"), "url": reference}
        for name, reference in zip(names[:3], references, strict=True)
    ]
    assert email["raw_email_link"] == references[2]
    assert email["body"] == "body"


def test_partial_failures_checkpoint_only_the_confirmed_prefix(direct_app, httpx2_mock):
    app = direct_app
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state

    def respond(request):
        index = int(json.loads(request.content)["rule_title"])
        if index == 2:
            raise httpx2.ReadTimeout(TOKEN)
        if index in {1, 3}:
            return MockResponse({1: 403, 3: 503}[index], text=TOKEN)
        return MockResponse(201, json={"_time": "now", "finding_id": str(index)})

    route = httpx2_mock.post(ENDPOINT).mock(side_effect=respond)

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        progress = {"indices": []}
        for index in range(5):
            progress["indices"].append(index)
            state["progress"] = progress
            yield Finding(rule_title=str(index))
        state["cursor"] = 5

    assert poll(OnESPollParams())
    result = outcome(app)
    assert result.get_summary() == {
        "status": "partial",
        "created": 2,
        "failed": 3,
        "polling_failed": False,
        "attachments_uploaded": 0,
        "attachments_failed": 0,
        "links_queued": 0,
        "links_failed": 0,
    }
    assert [row.get("error_code") for row in result.get_data()] == [
        None,
        "authorization",
        "timeout",
        "unavailable",
        None,
    ]
    assert route.call_count == 9
    assert state.get_all() == {"progress": {"indices": [0]}}
    assert "last confirmed checkpoint" in result.get_message()
    assert not state.in_transaction
    assert TOKEN not in repr(vars(result))


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"index": 1, "success": True}],
        [{"index": False, "success": True}],
        [{"index": 0, "success": 1}],
    ],
)
def test_ambiguous_bulk_results_do_not_advance_checkpoint(direct_app, mocker, rows):
    app = direct_app
    state = AssetState(app.actions_manager, "ingest", "1", encrypted=False)
    state.put_all({"progress": {"cursor": 10}})
    app.asset._ingest_state = state
    mocker.patch.object(
        app.soar_client, "create_findings_bulk", return_value={"results": rows}
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        state["progress"]["cursor"] += 1
        yield Finding(rule_title="next")

    assert not poll(OnESPollParams())
    assert state.get_all() == {"progress": {"cursor": 10}}
    assert not state.in_transaction
    assert outcome(app).get_summary()["polling_errors"] == [
        {"stage": "create_findings", "error_type": "FindingAPIError"}
    ]


@pytest.mark.parametrize("with_attachments", [False, True])
@pytest.mark.parametrize("failure", [403, 429, 503, "timeout"])
def test_failed_email_replays_with_the_same_idempotency_key(
    direct_app,
    poll_attachments,
    httpx2_mock,
    mocker,
    monkeypatch,
    with_attachments,
    failure,
):
    app = direct_app
    saved = {}
    mocker.patch.object(
        app.actions_manager, "load_state", side_effect=lambda: dict(saved)
    )
    mocker.patch.object(app.actions_manager, "save_state", side_effect=saved.update)
    state = AssetState(app.actions_manager, "ingest", "1", encrypted=False)
    app.asset._ingest_state = state
    if not with_attachments:
        monkeypatch.setattr(app.soar_client, "MAX_BULK_FINDINGS", 2)
    seen = []
    keys = {}
    reject = True

    def create(request):
        payload = json.loads(request.content)
        index = int(payload["rule_title"])
        seen.append(index)
        keys.setdefault(index, set()).add(payload["source_event_guid"])
        if reject and index == 2:
            if failure == "timeout":
                raise httpx2.ReadTimeout(TOKEN)
            return MockResponse(failure, text=TOKEN)
        return MockResponse(201, json={"_time": "now", "finding_id": str(index)})

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        try:
            for index in range(state.get("cursor", 0), 6):
                state["cursor"] = index + 1
                finding = (
                    attached_finding(str(index), names=("email.eml",) * 7)
                    if with_attachments
                    else Finding(rule_title=str(index))
                )
                finding.source_record_id = str(index)
                yield finding
        finally:
            if reject:
                state["cleanup"] = True

    assert poll(OnESPollParams())
    assert sorted(seen[:2]) == [0, 1]
    assert sorted(seen[2:4]) == [2, 3]
    assert seen[4:] == ([] if failure == 403 else [2, 2])
    assert state["cursor"] == 2
    assert saved["ingest"]["cursor"] == 2
    assert "cleanup" not in state
    assert not state.in_transaction
    assert outcome(app).get_summary()["failed"] == 1
    reject = False
    seen.clear()
    assert poll(OnESPollParams())
    assert sorted(seen) == [2, 3, 4, 5]
    assert all(len(guids) == 1 for guids in keys.values())
    assert state["cursor"] == 6
    assert not state.in_transaction


@pytest.mark.parametrize("finding_count", [1, 2])
def test_tls_failure_reason_is_in_poll_results_and_warning(
    direct_app, mocker, capsys, finding_count
):
    def fail(_client, _request):
        error = ssl.SSLCertVerificationError(TOKEN)
        error.verify_code = 19
        raise httpx2.ConnectError(TOKEN) from error

    send = mocker.patch.object(httpx2.Client, "send", autospec=True, side_effect=fail)

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        for index in range(finding_count):
            yield Finding(rule_title=f"IMAP message {index}")

    assert not poll(OnESPollParams())
    assert send.call_count == 3 * finding_count
    rows = outcome(direct_app).get_data()
    assert len(rows) == finding_count
    for row in rows:
        assert row["error_code"] == "unavailable"
        assert row["transport_reason"] == "tls_self_signed_cert_in_chain"
        assert "status_code" not in row
        assert TOKEN not in repr(row)
    logs = capsys.readouterr().out
    assert logs.count("transport_reason=tls_self_signed_cert_in_chain") == finding_count
    assert TOKEN not in logs


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize("limit", [0, 3])
def test_rejected_records_do_not_block_later_batches(
    direct_app, httpx2_mock, mocker, monkeypatch, capsys, is_async, limit
):
    app = direct_app
    saved = {}
    mocker.patch.object(
        app.actions_manager, "load_state", side_effect=lambda: dict(saved)
    )
    mocker.patch.object(app.actions_manager, "save_state", side_effect=saved.update)
    app.asset._ingest_state = AssetState(
        app.actions_manager, "ingest", "1", encrypted=False
    )
    monkeypatch.setattr(app.soar_client, "MAX_BULK_FINDINGS", 2)
    seen = []

    def create(request):
        index = int(json.loads(request.content)["rule_title"])
        seen.append(index)
        if index < 2:
            return MockResponse(422, text=TOKEN)
        return MockResponse(201, json={"_time": "now", "finding_id": str(index)})

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)

    def emails():
        state = app.asset.ingest_state
        for index in range(state.get("cursor", 0), 5):
            state["cursor"] = index + 1
            yield Finding(rule_title=str(index))

    if is_async:

        @app.on_es_poll()
        async def poll(params: OnESPollParams) -> AsyncGenerator[Finding, int | None]:
            for finding in emails():
                yield finding
    else:

        @app.on_es_poll()
        def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
            yield from emails()

    assert poll(OnESPollParams(container_count=limit))
    processed = limit or 5
    assert sorted(seen) == list(range(processed))
    assert saved["ingest"]["cursor"] == processed
    summary = outcome(app).get_summary()
    assert summary["created"] == processed - 2
    assert summary["failed"] == 2
    assert summary["status"] == "partial"
    assert summary["rejected"] == 2
    assert [
        row["index"]
        for row in outcome(app).get_data()
        if row.get("disposition") == "rejected"
    ] == [0, 1]
    assert not summary["polling_failed"]
    logs = capsys.readouterr().out
    assert logs.count("ES polling rejected finding at index") == 2
    assert "error_code=validation" in logs
    assert "status_code=422" in logs
    assert TOKEN not in logs

    # The next poll starts after the persisted checkpoint.
    app.asset._ingest_state = AssetState(
        app.actions_manager, "ingest", "1", encrypted=False
    )
    seen.clear()
    assert poll(OnESPollParams())
    assert sorted(seen) == list(range(processed, 5))
    assert saved["ingest"]["cursor"] == 5


@pytest.mark.parametrize("is_async", [False, True])
def test_handler_failure_preserves_previous_batch_checkpoint(
    direct_app,
    httpx2_mock,
    mocker,
    monkeypatch,
    is_async,
):
    app = direct_app
    saved = {}
    mocker.patch.object(
        app.actions_manager, "load_state", side_effect=lambda: dict(saved)
    )
    mocker.patch.object(app.actions_manager, "save_state", side_effect=saved.update)
    state = AssetState(app.actions_manager, "ingest", "1", encrypted=False)
    app.asset._ingest_state = state
    monkeypatch.setattr(app.soar_client, "MAX_BULK_FINDINGS", 2)
    httpx2_mock.post(ENDPOINT).respond(201, json={"_time": "now", "finding_id": "id"})

    def findings():
        for index in range(3):
            state["cursor"] = index + 1
            yield Finding(rule_title=str(index))
        raise RuntimeError(TOKEN)

    if is_async:

        @app.on_es_poll()
        async def poll(params: OnESPollParams) -> AsyncGenerator[Finding, int | None]:
            for finding in findings():
                yield finding
    else:

        @app.on_es_poll()
        def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
            yield from findings()

    assert not poll(OnESPollParams())
    assert state["cursor"] == 2
    assert saved["ingest"]["cursor"] == 2
    assert outcome(app).get_summary()["created"] == 2
    assert outcome(app).get_summary()["failed"] == 0
    assert not state.in_transaction


@pytest.mark.httpx2(assert_all_called=False)
@pytest.mark.parametrize("all_invalid", [False, True])
def test_invalid_items_do_not_abort_poll(direct_app, httpx2_mock, all_invalid):
    app = direct_app
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={"_time": "now", "finding_id": "valid"}
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield "invalid"
        yield Finding(rule_title="invalid data", additional_fields={"x": object()})
        if not all_invalid:
            yield Finding(rule_title="valid")

    assert poll(OnESPollParams()) is (not all_invalid)
    result = outcome(app)
    assert result.get_summary()["failed"] == 2
    assert result.get_summary()["created"] == (0 if all_invalid else 1)
    assert route.call_count == (0 if all_invalid else 1)
    assert "private contents" not in repr(vars(result))


def test_invalid_yield_is_reported_and_checkpointed(direct_app, httpx2_mock):
    app = direct_app
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        state["cursor"] = 1
        yield "invalid"

    assert not poll(OnESPollParams())
    assert state["cursor"] == 1
    assert outcome(app).get_data()[0]["disposition"] == "rejected"
    assert not httpx2_mock.calls
    assert not state.in_transaction


def test_poll_interrupt_rolls_back_only_the_unfinished_batch(
    direct_app, mocker, monkeypatch
):
    app = direct_app
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state
    monkeypatch.setattr(app.soar_client, "MAX_BULK_FINDINGS", 2)
    closed = []

    mocker.patch.object(
        app.soar_client,
        "create_findings_bulk",
        side_effect=[
            {
                "results": [
                    {"index": index, "success": True, "finding_id": str(index)}
                    for index in range(2)
                ]
            },
            KeyboardInterrupt(),
        ],
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        try:
            for index in range(4):
                state["cursor"] = index + 1
                yield Finding(rule_title=str(index))
        finally:
            closed.append(True)

    with pytest.raises(KeyboardInterrupt):
        poll(OnESPollParams())

    assert state["cursor"] == 2
    assert not state.in_transaction
    assert closed == [True]
    app.actions_manager.add_result.assert_not_called()


@pytest.mark.parametrize(
    "failure", ["iteration", "close", "begin", "commit", "rollback"]
)
def test_handler_and_state_errors_are_safe_and_close_execution(
    direct_app, mocker, failure, caplog, capsys
):
    app = direct_app
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state
    mocker.patch.object(
        app.soar_client,
        "create_findings_bulk",
        return_value={"results": [{"index": 0, "success": True, "finding_id": "id"}]},
    )
    if failure in {"begin", "commit", "rollback"}:
        mocker.patch.object(
            state,
            "begin_transaction" if failure == "begin" else failure,
            side_effect=RuntimeError(TOKEN),
        )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        try:
            if failure in {"iteration", "rollback"}:
                state["cursor"] = 99
                raise RuntimeError(TOKEN)
            if failure == "close":
                yield Finding(rule_title="close")
            yield from ()
        finally:
            if failure == "close":
                raise RuntimeError(TOKEN)

    params = (
        OnESPollParams(container_count=1) if failure == "close" else OnESPollParams()
    )
    assert not poll(params)
    assert outcome(app).get_summary()["polling_failed"]
    first = outcome(app).get_summary()["polling_errors"][0]
    assert first == {
        "stage": {
            "iteration": "poll",
            "close": "generator_close",
            "begin": "state_begin",
            "commit": "state_commit",
            "rollback": "poll",
        }[failure],
        "error_type": "RuntimeError",
    }
    if failure == "rollback":
        assert all(
            error["stage"] == "state_rollback"
            for error in outcome(app).get_summary()["polling_errors"][1:]
        )
    assert (
        f"stage={first['stage']} error_type=RuntimeError" in outcome(app).get_message()
    )
    assert TOKEN not in repr(vars(outcome(app)))
    assert TOKEN not in caplog.text
    assert TOKEN not in capsys.readouterr().out
    assert params.access_token is None


@pytest.mark.parametrize(
    "error, expected_type",
    [
        (
            httpx2.HTTPStatusError(
                TOKEN, request=httpx2.Request("GET", URL), response=httpx2.Response(403)
            ),
            "HTTPStatusError",
        ),
        (httpx2.ReadTimeout(TOKEN), "TimeoutException"),
        (httpx2.ConnectError(TOKEN), "TransportError"),
        (FindingAPIError(TOKEN, status_code=429), "FindingAPIError"),
        (ActionFailure(TOKEN), "ActionFailure"),
        (TimeoutError(TOKEN), "TimeoutError"),
        (ConnectionError(TOKEN), "ConnectionError"),
        (KeyError(TOKEN), "KeyError"),
        (TypeError(TOKEN), "TypeError"),
        (ValueError(TOKEN), "ValueError"),
        (RuntimeError(TOKEN), "RuntimeError"),
        (OSError(TOKEN), "OSError"),
        (type(TOKEN, (Exception,), {})(TOKEN), "Exception"),
    ],
)
def test_poll_diagnostics_allowlist_exception_types(error, expected_type):
    details = _poll_error_details("poll", error)
    assert details["error_type"] == expected_type
    assert TOKEN not in repr(details)
    if isinstance(error, httpx2.HTTPStatusError):
        assert details["status_code"] == 403
    elif isinstance(error, FindingAPIError):
        assert details["status_code"] == 429


@pytest.mark.parametrize("status", [True, 99, 600, TOKEN])
def test_poll_diagnostics_reject_invalid_http_status(status):
    error = FindingAPIError(TOKEN, status_code=status)
    assert _poll_error_details("poll", error) == {
        "stage": "poll",
        "error_type": "FindingAPIError",
    }


def test_poll_diagnostics_never_format_or_trust_exception_properties():
    class PrivateError(Exception):
        @property
        def status_code(self):
            raise RuntimeError(TOKEN)

        def __str__(self):
            raise AssertionError("diagnostics must not format exceptions")

    assert _poll_error_details("poll", PrivateError(TOKEN)) == {
        "stage": "poll",
        "error_type": "Exception",
    }


@pytest.mark.parametrize("code", ["UNAVAILABLE", TOKEN, None])
def test_poll_diagnostics_allowlist_optional_rpc_codes(monkeypatch, code):
    class RpcError(Exception):
        def code(self):
            if code is None:
                raise RuntimeError(TOKEN)
            return SimpleNamespace(name=code)

        def __str__(self):
            raise AssertionError("diagnostics must not format exceptions")

    monkeypatch.setitem(sys.modules, "grpc", SimpleNamespace(RpcError=RpcError))
    details = _poll_error_details("state_commit", RpcError(TOKEN))
    assert details == {
        "stage": "state_commit",
        "error_type": "RpcError",
        **({"rpc_code": code} if code == "UNAVAILABLE" else {}),
    }


@pytest.mark.parametrize(
    "target, stage",
    [
        ("_finding_default_updates", "prepare_findings"),
        ("_upload_poll_attachments", "upload_attachments"),
        ("_create_poll_findings", "create_findings"),
        ("_queue_poll_attachment_links", "associate_attachments"),
    ],
)
def test_batch_exception_reports_phase_without_claiming_no_work(
    direct_app, mocker, target, stage, capsys
):
    app = direct_app
    mocker.patch(
        "soar_sdk.decorators._es_poll._create_poll_findings",
        return_value=[{"index": 0, "success": True, "finding_id": "id"}],
    )
    mocker.patch(
        f"soar_sdk.decorators._es_poll.{target}", side_effect=RuntimeError(TOKEN)
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title="synthetic")

    assert not poll(OnESPollParams())
    result = outcome(app)
    assert result.get_summary()["polling_errors"] == [
        {"stage": stage, "error_type": "RuntimeError"}
    ]
    assert f"stage={stage}" in result.get_message()
    output = capsys.readouterr().out
    assert "findings_accepted=1 findings_recorded=0 pending_findings=1" in output
    assert TOKEN not in output + repr(vars(result))


def test_primary_http_error_survives_generator_cleanup_failure(direct_app, mocker):
    app = direct_app
    mocker.patch.object(app.soar_client, "MAX_BULK_FINDINGS", 1)
    mocker.patch(
        "soar_sdk.decorators._es_poll._create_poll_findings",
        side_effect=FindingAPIError(TOKEN, status_code=503),
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        try:
            yield Finding(rule_title="synthetic")
        finally:
            raise RuntimeError(TOKEN)

    assert not poll(OnESPollParams())
    result = outcome(app)
    assert result.get_summary()["polling_errors"] == [
        {
            "stage": "create_findings",
            "error_type": "FindingAPIError",
            "status_code": 503,
        },
        {"stage": "generator_close", "error_type": "RuntimeError"},
    ]
    assert result.get_message().endswith(
        "stage=create_findings error_type=FindingAPIError status_code=503"
    )
    assert TOKEN not in repr(vars(result))


def test_commit_rpc_failure_is_visible_in_run_message(direct_app, monkeypatch, mocker):
    class RpcError(Exception):
        def code(self):
            return SimpleNamespace(name="UNAVAILABLE")

    monkeypatch.setitem(sys.modules, "grpc", SimpleNamespace(RpcError=RpcError))
    app = direct_app
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state
    mocker.patch.object(state, "commit", side_effect=RpcError(TOKEN))

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield from ()

    assert not poll(OnESPollParams())
    result = outcome(app)
    assert result.get_summary()["created"] == result.get_summary()["failed"] == 0
    assert result.get_message().endswith(
        "stage=state_commit error_type=RpcError rpc_code=UNAVAILABLE"
    )
    assert result.get_summary()["polling_errors"] == [
        {"stage": "state_commit", "error_type": "RpcError", "rpc_code": "UNAVAILABLE"}
    ]


def test_runtime_context_failure_never_enters_handler(direct_app, monkeypatch):
    import sys

    app = direct_app
    monkeypatch.setitem(
        sys.modules,
        "es_poll_api",
        SimpleNamespace(
            get_es_context=lambda: (_ for _ in ()).throw(RuntimeError(TOKEN))
        ),
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        raise AssertionError("handler called")
        yield

    assert not poll(OnESPollParams())
    assert TOKEN not in outcome(app).get_message()


@pytest.mark.parametrize(
    "error", [ModuleNotFoundError(TOKEN, name="dependency"), RuntimeError(TOKEN)]
)
def test_broken_bridge_import_does_not_expose_secrets(mocker, error):
    mocker.patch("soar_sdk.apis._es_findings.import_module", side_effect=error)
    with pytest.raises(FindingConfigurationError) as caught:
        _get_runtime_es_context()
    assert caught.value.__context__ is None
    assert TOKEN not in "".join(traceback.format_exception(caught.value))


def test_non_es_runtime_retains_classic_context(monkeypatch):
    import sys

    monkeypatch.setitem(
        sys.modules, "es_poll_api", SimpleNamespace(get_es_context=lambda: None)
    )
    assert _get_runtime_es_context() is None


@pytest.fixture
def poll_attachments(direct_app, monkeypatch, mocker):
    from datetime import UTC, datetime, timedelta
    from uuid import UUID

    from soar_sdk.exceptions import AttachmentUploadError
    from soar_sdk.models.attachment_upload import AttachmentUploadResult

    bridge = SimpleNamespace(
        get_upload_targets=mocker.Mock(),
        associate_subject_attachments=mocker.Mock(return_value="queue-message"),
    )
    issued = []
    paths = []
    events = []

    def reserve(names, key):
        UUID(key)
        events.append("reserve")
        targets = []
        for name in names:
            identifier = str(UUID(int=len(issued) + 1))
            issued.append(identifier)
            targets.append(
                {
                    "attachment_id": identifier,
                    "file_name": name,
                    "upload_url": "https://s3.example/upload?signature=signed-secret",
                    "form_fields": [{"name": "key", "value": "form-secret"}],
                    "expires_at": datetime.now(UTC) + timedelta(minutes=5),
                    "max_size_bytes": 10000,
                }
            )
        return targets

    bridge.get_upload_targets.side_effect = reserve
    monkeypatch.setitem(sys.modules, "attachment_api", bridge)
    monkeypatch.setattr(
        sys.modules["es_poll_api"],
        "get_attachment_reference_base_url",
        lambda: URL + "/attachment-proxy",
        raising=False,
    )

    def upload(path, target, **kwargs):
        paths.append(path)
        events.append("upload")
        if target.file_name == "failed.eml" or not path.exists():
            raise AttachmentUploadError(
                "Upload failed.", error_code="file", attachment_id=target.attachment_id
            )
        assert path.read_bytes() == b"private-file-contents"
        return AttachmentUploadResult(
            attachment_id=target.attachment_id,
            file_name=target.file_name,
            size_bytes=path.stat().st_size,
        )

    upload_mock = mocker.patch.object(
        direct_app.soar_client.attachments, "upload_file", side_effect=upload
    )
    return SimpleNamespace(
        bridge=bridge,
        issued=issued,
        paths=paths,
        events=events,
        upload_mock=upload_mock,
    )


def attached_finding(title="mail", names=("email.eml",), *, raw=True):
    from soar_sdk.models.finding import FindingAttachment

    return Finding(
        rule_title=title,
        attachments=[
            FindingAttachment(
                file_name=name,
                data=b"private-file-contents",
                is_raw_email=raw,
            )
            for name in names
        ],
    )


@pytest.mark.parametrize("is_async", [False, True])
@pytest.mark.parametrize(
    "source, analysis, automation",
    [("omitted", False, False)]
    + [
        (source, analysis, automation)
        for source in ("finding", "asset")
        for analysis, automation in (
            (False, False),
            (True, False),
            (False, True),
            (True, True),
        )
    ],
)
def test_poll_preserves_consumer_flags_before_async_association(
    direct_app, poll_attachments, httpx2_mock, source, analysis, automation, is_async
):
    from soar_sdk.models.finding import FindingEmail

    app = direct_app
    context = poll_attachments
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state
    items = [
        attached_finding(),
        Finding(
            rule_title="already readable",
            email=FindingEmail(raw_email_link="https://files.example/ready"),
        ),
    ]
    if source == "asset":
        app._es_ingest_config.update(
            es_run_threat_analysis=analysis, es_launch_automation=automation
        )
    elif source == "finding":
        for item in items:
            item.run_threat_analysis = analysis
            item.launch_automation = automation
    for item in items:
        item.automation_rule = "playbook"
    pending_links = []
    persisted_links = []
    seen = []

    def create(request):
        payload = json.loads(request.content)
        seen.append(payload)
        context.events.append("create")
        # ES owns consumer capabilities; flags must not prevent ingestion while
        # attachment associations are still queued asynchronously.
        assert not persisted_links
        assert payload["run_threat_analysis"] is analysis
        assert payload["launch_automation"] is automation
        return MockResponse(
            201,
            json={
                "_time": "now",
                "finding_id": "finding-2"
                if payload["rule_title"] == "already readable"
                else "finding-1",
            },
        )

    def enqueue(associations):
        context.events.append("link_ack")
        pending_links.extend(associations)
        return "queue-message"

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)
    context.bridge.associate_subject_attachments.side_effect = enqueue

    def findings():
        for index, item in enumerate(items):
            state["cursor"] = index + 1
            yield item

    if is_async:

        @app.on_es_poll()
        async def poll(params: OnESPollParams) -> AsyncGenerator[Finding, int | None]:
            for item in findings():
                yield item
    else:

        @app.on_es_poll()
        def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
            yield from findings()

    assert poll(OnESPollParams())
    result = outcome(app)
    assert context.events == ["reserve", "upload", "create", "create", "link_ack"]
    assert pending_links == [
        {"subject_id": "finding-1", "attachment_ids": context.issued}
    ]
    # The queue has ACKed, but Timeline still cannot serve the attachment.
    assert not persisted_links
    assert result.get_data()[0]["finding_id"] == "finding-1"
    assert result.get_data()[1]["finding_id"] == "finding-2"
    assert result.get_data()[0]["attachment_links"]["status"] == "queued"
    assert state["cursor"] == 2
    summary = result.get_summary()
    assert summary["created"] == 2
    assert summary["failed"] == 0
    assert summary["status"] == "success"
    assert not state.in_transaction
    assert all(not path.exists() for path in context.paths)


@pytest.mark.parametrize("link_fails", [False, True])
def test_poll_upload_create_and_link_preserve_ownership(
    direct_app, poll_attachments, httpx2_mock, link_fails, caplog
):
    from pathlib import Path

    from jsonschema import Draft4Validator, FormatChecker

    app = direct_app
    context = poll_attachments
    seen = {}
    schemas = json.loads(
        (Path(__file__).parent / "fixtures/es_findings_openapi.json").read_text()
    )
    # Use the same captured OpenAPI definition as the transport contract tests.
    if link_fails:
        context.bridge.associate_subject_attachments.side_effect = RuntimeError(TOKEN)

    def create(request):
        assert context.events.count("upload") == 4
        context.events.append("create")
        payload = json.loads(request.content)
        Draft4Validator(
            {**schemas, "$ref": "#/components/schemas/CreateManualFindingRequest"},
            format_checker=FormatChecker(),
        ).validate(payload)
        title = payload["rule_title"]
        seen[title] = payload
        if title == "rejected":
            return MockResponse(503, text=TOKEN)
        return MockResponse(
            201, json={"_time": "now", "finding_id": f"finding-{title}"}
        )

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)
    items = [
        attached_finding("first", names=("email.eml", "failed.eml")),
        attached_finding("rejected"),
        attached_finding("last"),
        Finding(rule_title="no files"),
    ]

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield from items

    assert poll(OnESPollParams())
    assert context.bridge.get_upload_targets.call_count == 1
    assert context.bridge.get_upload_targets.call_args.args[0] == [
        "email.eml",
        "failed.eml",
        "email.eml",
        "email.eml",
    ]
    expected = [
        {"subject_id": "finding-first", "attachment_ids": [context.issued[0]]},
        {"subject_id": "finding-last", "attachment_ids": [context.issued[3]]},
    ]
    context.bridge.associate_subject_attachments.assert_called_once_with(expected)
    assert len(seen["first"]["email"]["attachments"]) == 1
    assert (
        seen["first"]["email"]["raw_email_link"]
        == URL + "/attachment-proxy?attachment_id=" + context.issued[0]
    )
    assert "email" not in seen["no files"]
    assert all(not path.exists() for path in context.paths)
    rows = outcome(app).get_data()
    assert rows[0]["attachment_links"]["status"] == (
        "failed" if link_fails else "queued"
    )
    assert "attachment_links" not in rows[1]
    summary = outcome(app).get_summary()
    assert summary["created"] == 3
    assert summary["failed"] == 1
    assert summary["attachments_uploaded"] == 3
    assert summary["attachments_failed"] == 1
    assert summary["links_queued"] == (0 if link_fails else 2)
    assert summary["links_failed"] == (2 if link_fails else 0)
    assert items[0].email is None
    rendered = repr(vars(outcome(app))) + caplog.text
    for secret in (TOKEN, "private-file-contents", "signed-secret", "form-secret"):
        assert secret not in rendered


@pytest.mark.parametrize("count", [1, 20, 21, 41])
def test_poll_attachment_reservations_are_bounded_and_unique(
    direct_app, poll_attachments, httpx2_mock, count
):
    app = direct_app
    httpx2_mock.post(ENDPOINT).respond(
        201, json={"_time": "now", "finding_id": "created"}
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield attached_finding(names=("same.eml",) * count, raw=False)

    assert poll(OnESPollParams())
    calls = poll_attachments.bridge.get_upload_targets.call_args_list
    assert [len(call.args[0]) for call in calls] == [
        min(20, count - start) for start in range(0, count, 20)
    ]
    assert len(set(poll_attachments.issued)) == count
    assert outcome(app).get_summary()["attachments_uploaded"] == count
    assert all(not path.exists() for path in poll_attachments.paths)


@pytest.mark.parametrize(
    "failure",
    ["reference", "reservation", "duplicate", "invalid_id", "tempdir", "write"],
)
def test_poll_attachment_preparation_failures_still_create_findings(
    direct_app, poll_attachments, httpx2_mock, mocker, failure
):
    from soar_sdk.decorators import _es_poll_attachments as module

    app = direct_app
    bridge = poll_attachments.bridge
    if failure == "reference":
        mocker.patch.object(
            sys.modules["es_poll_api"],
            "get_attachment_reference_base_url",
            side_effect=RuntimeError(TOKEN),
        )
    elif failure == "reservation":
        bridge.get_upload_targets.side_effect = RuntimeError(TOKEN)
    elif failure in {"duplicate", "invalid_id"}:
        reserve = bridge.get_upload_targets.side_effect

        def invalid(names, key):
            targets = reserve(names, key)
            targets[0]["attachment_id"] = (
                "invalid"
                if failure == "invalid_id"
                else "00000000-0000-0000-0000-000000000001"
            )
            return targets

        bridge.get_upload_targets.side_effect = invalid
    elif failure == "tempdir":
        mocker.patch.object(module, "TemporaryDirectory", side_effect=OSError(TOKEN))
    elif failure == "write":
        mocker.patch.object(module.Path, "write_bytes", side_effect=OSError(TOKEN))
    seen = []

    def create(request):
        seen.append(json.loads(request.content))
        return MockResponse(201, json={"_time": "now", "finding_id": "created"})

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        # The second reservation must not reuse the first chunk's IDs.
        yield attached_finding(
            names=("email.eml",) * (21 if failure == "duplicate" else 1)
        )

    assert poll(OnESPollParams())
    summary = outcome(app).get_summary()
    assert summary["created"] == 1
    assert summary["attachments_failed"] == 1
    assert summary["status"] == "partial"
    if failure != "duplicate":
        assert "attachments" not in seen[0]["email"]
        assert "raw_email_link" not in seen[0]["email"]
        bridge.associate_subject_attachments.assert_not_called()
    assert TOKEN not in repr(vars(outcome(app)))
    assert all(not path.exists() for path in poll_attachments.paths)


@pytest.mark.parametrize(
    "route",
    [
        "https://other.example/attachment-proxy",
        "ftp://es.example:8089/path",
        URL + "/path?secret=value",
        URL + "/path#fragment",
        "https://user:password@es.example:8089/path",
        "not a url",
        123,
    ],
)
def test_reference_route_is_trusted_same_origin(direct_app, monkeypatch, route):
    from soar_sdk.decorators._es_poll_attachments import _reference_base_url

    monkeypatch.setattr(
        sys.modules["es_poll_api"],
        "get_attachment_reference_base_url",
        lambda: route,
        raising=False,
    )
    with pytest.raises(ValueError, match="route is unavailable") as caught:
        _reference_base_url(URL)
    assert caught.value.__context__ is None


def test_poll_splits_finding_batches_before_attachment_limit(
    direct_app, poll_attachments, httpx2_mock
):
    from uuid import UUID

    def create(request):
        index = int(json.loads(request.content)["rule_title"])
        return MockResponse(201, json={"_time": "now", "finding_id": str(index + 1)})

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        for index in range(26):
            yield attached_finding(str(index))

    assert poll(OnESPollParams())
    assert [
        len(call.args[0])
        for call in poll_attachments.bridge.get_upload_targets.call_args_list
    ] == [20, 6]
    assert [
        len(call.args[0])
        for call in poll_attachments.bridge.associate_subject_attachments.call_args_list
    ] == [20, 6]
    linked = [
        entry
        for call in poll_attachments.bridge.associate_subject_attachments.call_args_list
        for entry in call.args[0]
    ]
    assert linked == [
        {"subject_id": str(i + 1), "attachment_ids": [str(UUID(int=i + 1))]}
        for i in range(26)
    ]
    assert outcome(direct_app).get_summary()["created"] == 26


def test_poll_composes_upload_and_finding_http_transports(
    direct_app, poll_attachments, mocker, monkeypatch, caplog
):
    from http.client import HTTPConnection
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from threading import Thread

    from soar_sdk.apis import _attachment_upload as uploader

    # Keep reservation and queueing at the bundle boundary, but exercise both
    # actual HTTP bodies against a local server. TLS is covered by uploader tests.
    mocker.stop(poll_attachments.upload_mock)
    events = []
    payloads = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if self.path.startswith("/upload"):
                assert TOKEN not in str(self.headers)
                assert b"private-file-contents" in body
                assert b"form-secret" in body
                events.append("upload")
                self.send_response(204)
                self.end_headers()
            else:
                assert events.count("upload") == 2
                assert self.headers["Authorization"] == "Bearer " + TOKEN
                events.append("create")
                finding = json.loads(body)
                payloads.append(finding)
                response = json.dumps(
                    {"_time": "now", "finding_id": f"created-{finding['rule_title']}"}
                ).encode()
                self.send_response(201)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        monkeypatch.setattr(
            sys.modules["es_poll_api"], "get_es_context", lambda: (base, TOKEN)
        )
        monkeypatch.setattr(
            sys.modules["es_poll_api"],
            "get_attachment_reference_base_url",
            lambda: base + "/attachment-proxy",
        )
        mocker.patch.object(
            uploader,
            "HTTPSConnection",
            side_effect=lambda *_args, **kwargs: HTTPConnection(
                "127.0.0.1", server.server_port, **kwargs
            ),
        )

        @direct_app.on_es_poll()
        def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
            yield attached_finding("first")
            yield attached_finding("second")

        try:
            assert poll(OnESPollParams())
        finally:
            server.shutdown()
            thread.join()
    assert events == ["upload", "upload", "create", "create"]
    poll_attachments.bridge.associate_subject_attachments.assert_called_once_with(
        [
            {"subject_id": f"created-{title}", "attachment_ids": [identifier]}
            for title, identifier in zip(
                ("first", "second"), poll_attachments.issued, strict=True
            )
        ]
    )
    assert outcome(direct_app).get_summary()["status"] == "success"
    rendered = repr(vars(outcome(direct_app))) + caplog.text
    for secret in (TOKEN, "private-file-contents", "signed-secret", "form-secret"):
        assert secret not in rendered


@pytest.mark.parametrize("first_write_fails", [False, True])
def test_poll_replaces_local_references_and_selects_last_successful_raw_email(
    direct_app, poll_attachments, httpx2_mock, mocker, first_write_fails
):
    from pathlib import Path

    from soar_sdk.models.finding import FindingEmail, FindingEmailAttachment

    finding = attached_finding(names=("first.eml", "second.eml"))
    finding.email = FindingEmail(
        body="body",
        raw_email_link="https://old.example/raw",
        attachments=[
            FindingEmailAttachment(filename="stale", url="https://old.example/file")
        ],
    )
    if first_write_fails:
        write = Path.write_bytes

        def fail_first(path, data):
            if path.name == "0":
                path.write_text("incomplete")
                raise OSError("private-file-contents")
            return write(path, data)

        mocker.patch.object(Path, "write_bytes", autospec=True, side_effect=fail_first)
    route = httpx2_mock.post(ENDPOINT).respond(
        201, json={"_time": "now", "finding_id": "created"}
    )

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield finding

    assert poll(OnESPollParams())
    email = json.loads(route.calls[0].request.content)["email"]
    assert email["body"] == "body"
    assert email["raw_email_link"].endswith(
        "attachment_id=" + poll_attachments.issued[1]
    )
    assert [item["filename"] for item in email["attachments"]] == (
        ["second.eml"] if first_write_fails else ["first.eml", "second.eml"]
    )
    assert finding.email.raw_email_link == "https://old.example/raw"
    assert finding.email.attachments[0].filename == "stale"
    assert all(not path.exists() for path in poll_attachments.paths)
    assert outcome(direct_app).get_summary()["attachments_failed"] == int(
        first_write_fails
    )


@pytest.mark.parametrize("failure", [429, 503, "timeout", "connection"])
@pytest.mark.parametrize("success_on", [2, 3, None])
@pytest.mark.parametrize("with_attachments", [False, True])
def test_create_retries_reuse_uploads_and_preserve_finding_identity(
    direct_app,
    poll_attachments,
    httpx2_mock,
    mocker,
    failure,
    success_on,
    with_attachments,
):
    app = direct_app
    context = poll_attachments
    requests = {title: [] for title in ("created", "retry", "forbidden")}
    retry_keys = []

    def create(request):
        title = json.loads(request.content)["rule_title"]
        requests[title].append(request.content)
        if title == "forbidden":
            return MockResponse(403, text=TOKEN)
        if title == "retry":
            retry_keys.append(json.loads(request.content)["source_event_guid"])
        if title == "retry" and len(requests[title]) != success_on:
            if failure == "timeout":
                raise httpx2.ReadTimeout(TOKEN)
            if failure == "connection":
                raise httpx2.ConnectError(TOKEN)
            return MockResponse(failure, text=TOKEN)
        return MockResponse(201, json={"_time": "now", "finding_id": title + "-id"})

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        for title in requests:
            yield (
                attached_finding(title, names=("email.eml", "failed.eml"))
                if with_attachments
                else Finding(rule_title=title)
            )

    assert poll(OnESPollParams())
    rows = outcome(app).get_data()
    assert [row["index"] for row in rows] == [0, 1, 2]
    assert rows[0]["finding_id"] == "created-id"
    assert rows[1]["success"] is (success_on is not None)
    if success_on:
        assert rows[1]["finding_id"] == "retry-id"
    assert rows[2]["error_code"] == "authorization"
    assert [len(items) for items in requests.values()] == [1, success_on or 3, 1]
    assert len(set(retry_keys)) == 1
    assert (
        len(set(requests["retry"])) == 1
    )  # Identical payload, including attachment IDs.
    from soar_sdk.decorators._es_poll import sleep

    assert (
        sleep.call_args_list
        == [mocker.call(1), mocker.call(2)][: (success_on or 3) - 1]
    )
    if with_attachments:
        context.bridge.get_upload_targets.assert_called_once()
        assert context.upload_mock.call_count == 6
        expected = [{"subject_id": "created-id", "attachment_ids": [context.issued[0]]}]
        if success_on:
            expected.append(
                {"subject_id": "retry-id", "attachment_ids": [context.issued[2]]}
            )
        context.bridge.associate_subject_attachments.assert_called_once_with(expected)
        assert all(not path.exists() for path in context.paths)
        for row in rows:
            assert [a["success"] for a in row["attachments"]] == [True, False]
    else:
        context.bridge.get_upload_targets.assert_not_called()
        context.upload_mock.assert_not_called()
        context.bridge.associate_subject_attachments.assert_not_called()
    rendered = repr(vars(outcome(app)))
    for secret in (TOKEN, "signed-secret", "form-secret", "private-file-contents"):
        assert secret not in rendered


def test_keyed_poll_reuses_finding_after_lost_response_and_manual_rerun(
    direct_app, httpx2_mock, mocker
):
    client = direct_app.soar_client
    asset = mocker.patch.object(client, "get_asset_id", return_value="asset-1")
    stored = {}
    attempts = []
    title = "Original title"

    def create(request):
        payload = json.loads(request.content)
        key = payload["source_event_guid"]
        assert "source_record_id" not in payload
        attempts.append(key)
        if key not in stored:
            stored[key] = f"finding-{len(stored) + 1}"
            if len(stored) == 1:
                raise httpx2.ReadTimeout("Response lost after write")
        return MockResponse(201, json={"_time": "now", "finding_id": stored[key]})

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title=title, source_record_id="mailbox/message-1")

    assert poll(OnESPollParams())
    assert outcome(direct_app).get_data()[0]["finding_id"] == "finding-1"
    title = "Changed title"
    assert poll(OnESPollParams(container_count=1))
    assert outcome(direct_app).get_data()[0]["finding_id"] == "finding-1"
    assert attempts == [attempts[0]] * 3
    assert len(stored) == 1

    asset.return_value = "asset-2"
    assert poll(OnESPollParams())
    assert outcome(direct_app).get_data()[0]["finding_id"] == "finding-2"
    assert attempts[-1] != attempts[0]


def test_successful_create_retry_commits_checkpoint(direct_app, httpx2_mock):
    app = direct_app
    state = AssetState(app.actions_manager, "ingest", "1")
    app.asset._ingest_state = state
    route = httpx2_mock.post(ENDPOINT).mock(
        side_effect=[
            MockResponse(429),
            MockResponse(201, json={"_time": "now", "finding_id": "recovered"}),
        ]
    )

    @app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        state["cursor"] = 1
        yield Finding(rule_title="retry")

    assert poll(OnESPollParams())
    assert state["cursor"] == 1
    assert not state.in_transaction
    assert outcome(app).get_summary()["status"] == "success"
    assert route.call_count == 2


@pytest.mark.parametrize("status", [400, 401, 403, 422, 201])
def test_create_retry_stops_on_non_retryable_error(
    direct_app, httpx2_mock, mocker, status
):
    route = httpx2_mock.post(ENDPOINT).mock(
        side_effect=[
            MockResponse(429),
            MockResponse(status, json={"invalid": "response"}),
        ]
    )

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        yield Finding(rule_title="retry stops")

    assert not poll(OnESPollParams())
    assert route.call_count == 2
    assert outcome(direct_app).get_data()[0]["status_code"] == status
    from soar_sdk.decorators._es_poll import sleep

    sleep.assert_called_once_with(1)


def test_create_retries_remap_changing_subset_indexes(direct_app, httpx2_mock):
    calls = []
    attempts = {title: 0 for title in ("first", "second", "third")}

    def create(request):
        title = json.loads(request.content)["rule_title"]
        calls.append(title)
        attempts[title] += 1
        if (title == "first" and attempts[title] < 2) or (
            title == "third" and attempts[title] < 3
        ):
            return MockResponse(503)
        return MockResponse(201, json={"_time": "now", "finding_id": title})

    httpx2_mock.post(ENDPOINT).mock(side_effect=create)

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        for title in attempts:
            yield Finding(rule_title=title)

    assert poll(OnESPollParams())
    assert sorted(calls[:3]) == ["first", "second", "third"]
    assert sorted(calls[3:5]) == ["first", "third"]
    assert calls[5:] == ["third"]
    assert [row["finding_id"] for row in outcome(direct_app).get_data()] == list(
        attempts
    )
    assert outcome(direct_app).get_summary()["created"] == 3


@pytest.mark.parametrize("code", ["authentication", "mailbox"])
def test_poll_reports_allowlisted_connector_setup_reason(
    direct_app, code, caplog, capsys
):
    error = Exception(TOKEN)
    error.polling_error_code = code

    @direct_app.on_es_poll()
    def poll(params: OnESPollParams) -> Generator[Finding, int | None]:
        raise error
        yield  # pragma: no cover

    assert not poll(OnESPollParams())
    result = outcome(direct_app)
    assert result.get_summary()["polling_errors"] == [
        {"stage": "poll", "error_type": "Exception", "reason": code}
    ]
    assert result.get_summary()["created"] == result.get_summary()["failed"] == 0
    assert f"reason={code}" in result.get_message()
    assert f"reason={code}" in caplog.text + capsys.readouterr().out
    assert TOKEN not in repr(vars(result)) + caplog.text


@pytest.mark.parametrize("code", [None, TOKEN, [], 403])
def test_poll_drops_unrecognized_connector_reason(code):
    error = Exception(TOKEN)
    error.polling_error_code = code
    assert _poll_error_details("poll", error) == {
        "stage": "poll",
        "error_type": "Exception",
    }


def test_poll_ignores_raising_connector_reason_property():
    class ConnectorError(Exception):
        @property
        def polling_error_code(self):
            raise RuntimeError(TOKEN)

    assert _poll_error_details("poll", ConnectorError(TOKEN)) == {
        "stage": "poll",
        "error_type": "Exception",
    }
