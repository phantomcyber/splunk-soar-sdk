Direct ES Finding Creation
==========================

Connectors use the existing ``soar.create_finding(payload)`` and
``soar.create_findings_bulk(payloads)`` methods. The SDK selects the transport
through the execution runtime adapter: classic SOAR uses its existing proxy;
the ingestion bundle supplies the execution's paired ES context for direct public
API calls. The polling decorator selects this path when that context is present.
Connectors do not choose endpoints or pass credentials.

When ``finding_source`` is omitted, both polling transports use
``<app name> - <asset name>``, falling back to either available name and omitting
the field when both are empty. Direct polling reads the asset name from the
runtime's optional top-level ``asset_name`` input, separate from connector
configuration. Runtimes must supply that saved name to distinguish assets using
the same connector; older runtimes without it retain the app-name fallback.
An explicit ``finding_source``, including an empty string, is preserved.

The source of truth is the ES public OpenAPI specification
(``mcopenapi_public.yaml``),
particularly ``POST /public/v2/findings``, ``CreateManualFindingRequest``,
``CreateManualFindingResponse``, ``DrilldownSearch`` and ``DrilldownDashboard``.
The test fixture records the source revision and copies the referenced schemas.
Update the SDK models and fixture together when that contract changes.

Inputs and Return Values
------------------------

.. code-block:: python

   from soar_sdk.models.es_finding import CreateFindingRequest

   request = CreateFindingRequest(
       rule_title="Reported phishing email",
       security_domain="threat",
       finding_source="Mail connector",
   )
   response = soar.create_finding(request.to_dict())
   finding_id = response["finding_id"]

The existing return type is preserved: ``create_finding`` returns a dictionary,
not an ID string. Direct ES responses include ``finding_id`` and ``_time``, plus
other documented ES properties when supplied. Unknown response properties are
ignored. Invalid or credential-echoing success responses raise ``FindingAPIError``.

For existing ``Finding.to_dict()`` payloads, in direct mode only,
the SDK wraps a single reporter ``to``, ``cc`` or ``bcc`` address in a list and
converts an ``additional_fields`` mapping into ES name/value entries. String
values are required for those entries. Legacy dashboard objects combine ``app``
and ``dashboard_id`` into ``dashboard="app/dashboard_id"``; their token mappings
with string ``name`` and ``value`` become ``"name=value"`` strings. These
adaptations do not mutate the finding or the caller's dictionary. The OpenAPI
models retain their strict wire types, and classic SOAR receives the original
payload unchanged. Other fields must match the public ES contract.

``create_findings_bulk([request.to_dict(), ...])`` preserves its existing
25-finding limit and dictionary envelope: ``status``, ``created``, ``failed``,
``findings`` (successful IDs), ``container_ids`` and ``errors``. Classic SOAR's
proxy response is returned unchanged. In direct ES mode, the SDK issues one
single-create POST per input and additionally returns ordered ``results``:

.. code-block:: python

   batch = soar.create_findings_bulk([request.to_dict(), another_request.to_dict()])
   for result in batch["results"]:
       if result["success"]:
           finding_id = result["finding_id"]
       else:
           report_failure(result["index"], result["error_code"], result["message"])

Each direct result contains its zero-based ``index``, ``success`` and either
``finding_id`` or safe ``error_code``/``message`` and an HTTP ``status_code`` when
available. ``errors`` also contains the failed input indexes and safe messages.
The batch status is ``success``, ``partial`` or ``error``. Invalid items and HTTP
failures do not prevent later findings from being attempted. Empty input returns
an empty successful envelope. More than 25 inputs raises the existing ``ValueError``;
callers split larger batches before calling. The operation is not atomic.

ES OpenAPI also defines ``POST /public/v2/findings/bulk_create`` with a server
limit of 500 findings. That limit is distinct from the SDK's existing limit of
25. Its response supplies indexes for errors, but only a list of IDs for
successful findings. The inspected ES implementation partitions suppressed and
ordinary findings before building that ID list, so it can change the input
order. Correct per-input IDs (and attachment associations) require an indexed
success response or a server guarantee that the original order is preserved.
Do not infer finding-to-attachment mappings from an unordered ID list.

Direct mode creates no SOAR containers and returns ``container_ids: []``.
Supplying ``container_ids`` in direct mode raises ``FindingConfigurationError``;
classic mode retains its existing container-linking behavior.

Runtime Integration
-------------------

Direct polling accepts saved ES ingest settings (``es_security_domain``,
``es_urgency``, ``es_investigation_type``, drilldowns and analysis/automation flags)
from polling parameters. These override matching ``config.ingest`` defaults.
Classic polling and ordinary actions retain their existing input handling.

The protected ``SOARClient._get_es_finding_context()`` hook lazily calls the
ingestion bundle's ``es_poll_api.get_es_context()`` for the current execution's
``(base_url, token)``. It is called per single operation or once per bulk
operation; credentials are never cached on the SDK client. The token may be a
string or ``pydantic.SecretStr``. URL/token are internal transport inputs, not
new connector API arguments. The adapter must obtain them from execution-scoped
action data, never from asset configuration or hard-coded values.

Classic SOAR has no bridge and retains its proxy behavior. The companion
``soar-services`` change packages the bridge only in ingestion bundles. It exposes
context only for ``EXECUTOR_TASK_KIND=ingestion`` and ``ACTION_NAME=on_es_poll``.
The orchestrator supplies ``ES_BASE_URL`` from the credential's ``endpoint`` in
the same lookup that supplies ``ES_INGESTION_TOKEN``. The bridge reads the token
through ``RuntimeCredentials.current()``; it performs no credential retrieval or
refresh. Missing context or a broken bridge becomes a safe
``FindingConfigurationError``, with no silent proxy fallback.

During direct polling, ``OnESPollParams.base_url`` and ``access_token`` expose
the runtime context as read-only properties; ``access_token`` is a ``SecretStr``.
Their backing values are private attributes, excluded from manifests, model
dumps, JSON schemas and representations. They are cleared when polling exits.
They are not accepted as ordinary action parameters. Classic polling sees
``None`` for both. Token retrieval and refresh belong to automationOrchestrator.
In gateway mode (see below) ``access_token`` is ``None`` and ``base_url`` is the
bundle-provided Splunkd origin rather than the credential's endpoint.

``base_url`` accepts a stack origin (``https://stack:8089``) or the full OpenAPI
server URL (``https://stack:8089/servicesNS/nobody/missioncontrol``). For an origin,
the SDK adds the namespace prefix. A trailing slash is accepted. It then appends
``/public/v2/findings``; it does not use the RFC's
``/rest/findings`` path. URL credentials, query strings and fragments are rejected.
Use HTTPS for the paired stack; HTTP is supported for local simulation.

The runtime must supply an actual absolute endpoint URL. The inspected
ES publisher can publish a short stack identifier such as ``sh-i-abc123.stack``;
that value is not sufficient for routing. The SDK rejects it rather than
guessing a scheme, domain suffix or port. Confirm a full endpoint is published
for the ingestion credential before enabling this path. No separate tenant URL
mapping or connector-owned endpoint is introduced.

The private HTTP transport uses a separate client with TLS verification, no
redirects and a 30-second timeout per request. SOAR cookies/authentication are
never sent to ES. Neither single nor bulk direct operations retry POSTs. The
classic single and bulk timeout behavior is preserved.

Gateway Runtime Transport
-------------------------

The SDK advertises ``soar_sdk.apis.ES_RUNTIME_TRANSPORT_PROTOCOL = 1`` (a plain
``int`` in a module that imports nothing, so ``httpx2`` stays a lazy import).
A bundle that offers an ES gateway reads it and then returns the stack's Splunkd
origin with the reserved placeholder token ``es-gateway:placeholder`` from
``get_es_context()``, plus a fresh ``httpx2.BaseTransport`` from
``get_es_transport()`` on every call. The SDK sends finding requests through that
transport, one transport per single create or per bulk call. A bulk call drives one
transport from up to five worker threads through one client; the SDK closes it
exactly once. The gateway drops the placeholder ``Authorization`` header, so the
placeholder never authenticates anything.

The SDK picks the transport from where the resolved context came from, not from
which hooks an adapter overrides. Only the unmodified context object returned by the
stock ``es_poll_api`` lookup is paired with the bridge's transport; an override that
delegates to ``super()._get_es_finding_context()`` keeps that pairing. An adapter that
returns its own context goes direct to its own destination with its own token. An
adapter that unpacks and repacks the bridge context while keeping the placeholder
fails closed with a ``FindingConfigurationError`` ("ES polling runtime context is
unavailable.") and sends nothing.

.. list-table:: Compatibility
   :header-rows: 1

   * - Deployment
     - Behavior
   * - Classic SOAR (no ``es_poll_api``)
     - Proxy path, ``/rest/enterprise_security/findings``; no transport lookup.
   * - Bridge without ``get_es_transport`` (older bundle)
     - Direct client with the context URL and token.
   * - Gateway-capable bundle, no gateway (``get_es_transport()`` returns ``None``)
     - Direct client with the real context URL and token.
   * - Gateway and marker
     - All finding requests through the runtime transport.
   * - ``get_es_transport()`` raises or returns a non-transport
     - ``FindingConfigurationError`` ("ES polling runtime could not be loaded."),
       nothing is sent.
   * - Older SDK
     - Unchanged; the SDK does not advertise the marker, so the bundle does not
       offer the gateway.

Gateway outcomes (gateway mode only; direct mode keeps its classification):

.. list-table:: Gateway statuses
   :header-rows: 1

   * - Status
     - Exception / ``error_code``
     - Meaning
   * - 502, 504
     - ``FindingTimeoutError`` / ``timeout``, with ``status_code``
     - Unknown outcome: the write may have run.
   * - 503
     - ``FindingUnavailableError`` / ``unavailable``
     - Outcome not established: the gateway may have declined the request, or ES may
       have returned 503. Status alone cannot tell the two apart, so the SDK reports
       ``unavailable`` without claiming the write did or did not run.
   * - 413
     - ``FindingValidationError`` / ``validation``
     - Not retried (see below).

The gateway rejects a request body larger than 1 MiB (serialized JSON) with 413.
The same status can also follow a Relay failure after the write ran, and status alone
cannot tell the two apart, so a 413 is never retried. The limit is enforced by the gateway, not the SDK. Error messages stay fixed strings; response bodies, tokens
and the gateway address never appear in a message, ``__cause__`` or ``__context__``.

In polling, retry eligibility follows each finding's latest attempt. When an
attempt ended in a gateway 502 or 504 and the later attempts fail, the finding is
reported with that earlier ``timeout`` row (a later success replaces it and returns
its finding ID). A finding that ends unknown may exist without a returned ID; its
uploaded attachments stay unlinked and the checkpoint still advances, as for any
other final failure. If the transport cannot be set up for a retry, earlier rows are
kept and no retry request is sent. A setup failure before the first request aborts the
batch and the checkpoint is rolled back.

.. warning::

   In gateway mode ``OnESPollParams.access_token`` is ``None`` and ``base_url`` is the
   bundle-provided Splunkd origin. Connectors must create findings with
   ``soar.create_finding`` or ``soar.create_findings_bulk``; connector-owned direct ES
   calls that need the old credential have no SDK-side replacement in gateway mode.

Direct Polling and Attachments
------------------------------

``@app.on_es_poll()`` keeps the existing ``yield Finding`` interface. With runtime
ES context it uses direct creation without SOAR REST, containers or vault calls.
Asset defaults come from the supplied asset configuration's ``ingest`` mapping.
``App.handle()`` captures this mapping before classic ``IngestConfig`` validation;
ES settings do not require ``container_label`` or become connector asset fields.
Single and async generators are supported. Batch creation uses at most 25 findings
and normally at most 20 local attachments, the upload-target service limit;
``container_count`` limits attempted findings, including failures.

Each action-result data row contains the input index and the created finding ID
or safe failure details. The summary includes ``created``, ``failed``,
``polling_failed``, ``attachments_uploaded``, ``attachments_failed``, ``links_queued``,
``links_failed`` and ``status``. Mixed outcomes report ``partial``; all findings
in every processed batch are attempted. All-failed or handler/state failures report
an unsuccessful action.
An empty poll succeeds. Generators are closed on exit, including a count limit.

A direct finding request that fails TLS verification includes a
``transport_reason`` in the result row and the polling warning:

* ``tls_self_signed_cert`` when OpenSSL verification code 18 identifies a
  self-signed server certificate.
* ``tls_self_signed_cert_in_chain`` when OpenSSL verification code 19 identifies
  an untrusted self-signed certificate in the chain.
* ``tls_certificate_verification_failed`` for other certificate verification failures.

Other recognized TLS errors use ``tls_error``. These failures continue to
report ``error_code=unavailable``. The SDK does not include the raw exception text.

Handler, batch and checkpoint exceptions add ``polling_errors`` to the summary.
Each entry identifies the SDK ``stage`` and an allowlisted ``error_type``; a valid
HTTP ``status_code`` or recognized gRPC ``rpc_code`` is included when available.
Connectors may set ``polling_error_code`` on a setup exception to the fixed
code ``authentication`` or ``mailbox``. Recognized codes are exposed as
``reason`` in the summary, action message and error log; arbitrary values and
exception messages are never copied. Without a recognized code the SDK does
not guess the cause of a generic exception.
Use the SDK's ``PollingError`` for explicit failures, or wrap a polling generator
with ``diagnose_es_poll`` and supply a connector-specific classifier::

    from soar_sdk.exceptions import PollingError
    from soar_sdk.polling import diagnose_es_poll

    def classify_mail_error(error):
        # Match errors from this connector's API client only.
        if isinstance(error, MailClientAuthenticationError):
            return ("authentication", None)
        return None

    @app.on_es_poll()
    @diagnose_es_poll(classify_mail_error)
    def poll(params, soar, asset):
        yield from fetch_findings(params, soar, asset)

A classifier returns ``("authentication", status_code)``, ``("mailbox", status_code)``,
or ``None`` for an unknown failure. HTTP status codes must be integers from 100
through 599, or ``None``. The SDK supplies fixed messages and suppresses upstream
exception chaining for converted errors. Unknown failures, invalid classifier
results and classifier exceptions preserve the original failure. Existing
``PollingError`` instances pass through unchanged. Classification of service-specific
exceptions belongs in the connector; the SDK does not infer their meaning.
The decorator preserves yielded findings and generator cleanup without retrying
or changing checkpoints. For an explicit failure, raise
``PollingError("mailbox")`` instead of attaching diagnostic fields manually.

The action message includes the first error's details. Later cleanup errors are
retained in the summary without replacing the first failure. Error logs also
include counts of findings accepted from the connector, recorded outcomes and
pending batch entries. These are SDK counters, not counts of source emails read
or skipped, and recorded outcomes do not prove whether an interrupted ES request
created a finding.

For example, ``ES polling error: 0 created, 0 failed. stage=state_commit
error_type=RpcError rpc_code=UNAVAILABLE`` identifies a checkpoint-save failure
whose transport reported unavailability. A generic ``RuntimeError`` identifies
only the exception category; it does not establish its underlying cause. The
``poll`` stage includes connector-owned fetching, parsing and state access before
the next finding is yielded. Exception messages, arbitrary exception class names,
tracebacks, HTTP bodies, URLs, credentials and checkpoint values are omitted.

Each processed batch commits its ingest-state checkpoint, including finding
creation and validation failures. After the bounded retries described under
Errors and Retries, failed findings are skipped and polling continues with later
source messages. The next scheduled poll does not replay these checkpointed
messages. This favors continued ingestion over guaranteed delivery: skipped
messages can be lost, and the SDK does not provide a dead letter queue or
automatic replay. Safe warning logs record each skipped finding's input index,
error code and HTTP status when available, without source message contents.
Timeouts during the bounded retries can repeat a request that ES completed.
Handler or state failures roll back the current batch where possible.

Connectors must stage source progress in ``asset.ingest_state`` before each
``yield Finding`` and retain any unprocessed source IDs when polling out of order.
Updating the cursor only after the whole generator completes cannot provide
per-batch checkpoints. The SDK sees findings, not source email identities; an
exception while fetching or parsing an email before yielding a finding must be
handled by the connector to skip that email safely. Attachment upload or
association failures alone do not replay created findings. Classic SDK polling
behavior is unchanged.

For each yielded ``Finding``, local ``Finding.attachments`` are handled in order:

#. The decorator writes their bytes to SDK-owned temporary files and requests
   targets through ``soar.attachments.get_upload_targets``. Each
   attachment batch makes one bulk reservation with a new UUID idempotency key.
   A finding with more than 20 files uses consecutive reservations of at most 20.
   Returned IDs must be UUIDs and must not be reused anywhere in the run.
#. ``soar.attachments.upload_files`` uploads the files with at most four
   workers. Temporary files are removed on success and failure. Input names are
   metadata only; they are never used as local paths.
#. Only successful uploads populate ``email.attachments`` entries with
   ``filename``, ``filesize`` and ``url``. The last successful local attachment
   marked ``is_raw_email=True`` also supplies ``email.raw_email_link``, matching
   classic polling's selection rule. Local attachments replace the corresponding
   existing attachment references in a copy of the finding payload.
#. Findings are created with ordered individual POSTs. Their returned IDs are
   paired with their own successful attachment IDs in one bulk
   ``soar.attachments.associate_subject_attachments`` call per finding batch.
   Failed findings are never linked. Findings without files make no attachment
   calls. Transient finding creation failures are retried with the same uploaded
   attachment references. Attachment operations are not automatically retried.

The reference URL is provisional, pending the final ES attachment contract. Its
base route comes from the private execution bundle's
``es_poll_api.get_attachment_reference_base_url()``; the SDK appends
``?attachment_id=<UUID>``. It must use the same origin as the paired ES context.
No token or presigned URL is embedded. ES readers must interpret the reference
as an identity and retrieve content through the automation provider. It is not
a general-purpose download URL. The public OpenAPI schema accepts a URI but
does not yet define these reference semantics.

Reservation, reference-route and local-file failures are reported per attachment;
findings continue without failed files. Each finding result's ``attachments``
list preserves local attachment order. Upload outcomes include their stable ID,
success or safe failure details; failures before reservation have no ID.
``attachment_links`` records ``queued`` or ``failed`` with the affected IDs.
An attachment or link failure makes an otherwise successful poll ``partial``.

An attachment association acknowledgement confirms queued processing; it does
not guarantee that the attachment is readable. Findings with local attachments
may enable ``run_threat_analysis``: ES submits their raw email to Splunk Attack
Analyzer (SAA). This requires an ES version that retries reads of attachments
that are not yet available. Deploy that ES support before upgrading the SDK
for assets using this option. The SDK preserves the requested analysis flag;
it does not wait for analysis completion.

The SDK also preserves ``launch_automation`` without rejecting findings with
local attachments. ES owns automation-rule support and dispatch, which depend
on the active automation provider. Successful ingestion and an association
acknowledgement do not guarantee immediate attachment availability or automation
execution. Classic polling is unchanged.

Request Model Fields
--------------------

Import the following models from ``soar_sdk.models.es_finding``. ``rule_title``
and ``security_domain`` are required strings. All remaining request fields are
optional. ``None`` means omission; JSON null is not emitted. Omitted booleans
remain omitted, while explicit ``False`` is sent. ES owns defaults and
configuration-dependent rules such as requiring ``automation_rule`` when
``launch_automation`` is true, and URI/email format validation. Unknown request
fields and invalid types are
rejected instead of silently discarded.

.. list-table:: CreateFindingRequest
   :header-rows: 1
   :widths: 50 50

   * - Fields
     - Type and meaning
   * - ``rule_title``, ``security_domain``
     - Required strings: finding title and security domain.
   * - ``rule_description``
     - String: finding description.
   * - ``risk_object``, ``risk_object_type``
     - Strings: object and its type.
   * - ``risk_score``, ``risk_event_count``
     - Numbers; fractional values are supported by the schema.
   * - ``status``, ``urgency``, ``owner``, ``disposition``
     - Strings: ES labels or identifiers, as applicable.
   * - ``drilldown_searches``
     - List of ``DrilldownSearch`` objects.
   * - ``drilldown_dashboards``
     - List of ``DrilldownDashboard`` objects.
   * - ``annotations``
     - Mapping of strings to lists of strings, e.g. MITRE ATT&CK IDs.
   * - ``all_risk_objects``, ``source``, ``exclude_map_fields``
     - Lists of strings. The wire field is ``source``, not ``sources``.
   * - ``queue_id``, ``finding_source``, ``investigation_type``
     - Strings: queue, origin and investigation type.
   * - ``email``
     - ``PhishingEmail`` object described below.
   * - ``run_threat_analysis``, ``launch_automation``
     - Booleans controlling ES analysis and automation behavior.
   * - ``automation_rule``
     - String: automation rule/playbook name.
   * - ``additional_fields``
     - List of ``AdditionalField`` objects with optional string ``name`` and
       ``value``. Allowed event field names are validated by ES.

``DrilldownSearch`` requires string ``name``, ``search``, ``earliest`` and
``latest``. ``DrilldownDashboard`` requires string ``name`` and ``dashboard``;
optional ``tokens`` is a list of strings. These are the ES wire models, rather
than the classic SOAR dashboard model's ``app``, ``dashboard_id`` and name/value
token objects.

Existing ``Finding`` dashboard objects are adapted on the direct ES path:
``app="search", dashboard_id="mail"`` becomes ``dashboard="search/mail"``,
and each ``{"name": "form.user", "value": "$user$"}`` token becomes
``"form.user=$user$"``. Token order and values are preserved. Already formatted
ES dashboards and the caller's objects are unchanged; classic SOAR requests
retain their original dashboard shape.

``PhishingEmail`` has optional ``headers`` (free-form object), ``body`` (string),
``urls`` (list of strings), ``attachments`` (list of ``EmailAttachment``),
``raw_email_link`` (URI string) and ``reporter`` (``EmailReporter``).
``EmailAttachment`` requires ``filename`` (string); optional ``filesize`` is an
integer from 0 through 2147483647 and ``url`` is a URI string. These are finding
metadata, not file bytes or presigned upload targets.

``EmailReporter`` requires ``from_`` in Python (``from`` on the wire). Its optional
``to``, ``cc`` and ``bcc`` are lists of strings. ``subject``, ``message_id``, ``id``,
``body`` and ``date`` are optional strings. The SDK does not truncate content;
server-side processing follows the ES contract.

Response Fields
---------------

``CreateFindingResponse`` requires ``finding_id`` and ``_time`` (both strings).
The Python attribute for ``_time`` is ``created_time``; serialize with
``model_dump(by_alias=True, exclude_none=True)`` to retain ES names.

Optional string fields are ``risk_object``, ``risk_score``, ``creator``,
``status``, ``urgency``, ``disposition``, ``owner_realname``, ``info_max_time``,
``queue_id``, ``finding_source``, ``investigation_type`` and ``automation_rule``.
``risk_object_type`` is ``system``, ``user`` or ``other``. Response ``risk_score``
is a string even though the request uses a number. ``drilldown_searches`` and
``drilldown_dashboards`` are lists of free-form objects; ``email`` is a free-form
object. ``run_threat_analysis`` and ``launch_automation`` are optional booleans.

Explicit Attachment API Calls
-----------------------------

The decorator handles this sequence for yielded ``Finding.attachments``.
Callers managing files explicitly can use the same SDK APIs without yielding
those files again; they own the batch, references, outcomes and cleanup:

1. Collect findings and download their attachments to temporary files.
2. Use one ``soar.attachments.get_upload_targets`` call per connector
   batch, with exactly the total number of attachment filenames in that batch.
   Assign each file exactly one returned ID; never reuse an ID. The
   reservation service accepts at most 20 files per request, so connector batch
   sizing must respect that attachment limit. Do not request targets separately
   for each finding.
3. Upload bytes using ``soar.attachments.upload_files``. Track success for each
   attachment ID. Presigned URLs and multipart field values are credentials,
   not permanent finding links.
4. Populate the ES attachment-reference fields with successful
   uploads, then call ``soar.create_findings_bulk`` (or ``soar.create_finding`` for one finding).
5. For successfully created findings only, pass the returned IDs unchanged to
   ``soar.attachments.associate_subject_attachments``:

   .. code-block:: python

      batch = soar.create_findings_bulk([request.to_dict() for request in requests])
      results = batch["results"]
      associations = [
          {
              "subject_id": result["finding_id"],
              "attachment_ids": uploaded_ids_by_index[result["index"]],
          }
          for result in results
          if result["success"] and uploaded_ids_by_index.get(result["index"])
      ]
      if associations:
          message_id = soar.attachments.associate_subject_attachments(associations)

6. Report counts and per-finding/per-attachment failures, then delete temporary
   files in a ``finally`` block, whether the run succeeds or fails. Association
   returns a durable queue message ID; the attachment service completes the
   link asynchronously. Enqueueing does not confirm completed linking.

When there are no attachments, skip upload target creation, uploads and linking.
If upload URL reservation fails, mark those attachments failed and create findings
without attachment references. The direct polling decorator continues and reports
``partial``. An individual failed upload must be excluded from both
finding references and associations; other files/findings continue.

ES requires ``email.raw_email_link`` when ``run_threat_analysis=True``.
The direct polling decorator rejects immediate analysis or automation with
local attachments as described above. Callers composing the lower-level SDK
APIs must independently guarantee attachment readability before enabling these
flags. Those APIs preserve the requested flags; a failed raw email upload can
therefore cause ES to reject a finding requesting analysis.

Finding errors are recorded per input; failed findings must never be linked.
If association fails, report the affected finding-ID/attachment-ID pairs and keep
the already-created findings. Do not recreate findings to retry linking.
Connectors must not add their own retries around direct polling; its bounded
creation retries are described below.

Connector code must use SDK APIs for reservations, byte uploads, finding
creation, and associations, without direct gRPC,
S3, ES REST calls or hard-coded endpoints. ES tokens, presigned URLs and file
contents must be excluded from logs, errors and run results across all stages.
Connector migrations and durable association verification belong to the shared
integration flow. The direct polling decorator composes these SDK APIs without
changing classic SOAR container and vault behavior.

.. important::

   The inspected OpenAPI does not define an attachment-ID property. It declares
   ``email.raw_email_link`` and attachment URLs as URIs. The runtime-supplied
   reference format is temporary and requires the matching ES reader update.
   The association API accepts stable IDs separately. Successful schema
   validation alone does not prove the reference is readable.

   Association is asynchronous. An ES consumer can attempt a download before
   the attachment service has saved the finding-to-attachment link. Consumers
   must handle temporary unavailability; ES threat analysis requires the
   attachment-read retries described above. Queue acknowledgement is not a
   readiness guarantee.

Errors and Retries
------------------

All finding exceptions inherit ``FindingAPIError`` and SDK ``ActionFailure``.

.. list-table:: Error mapping
   :header-rows: 1

   * - Condition
     - Exception / result error_code
   * - Invalid local payload or ES 4xx other than 401/403/429
     - ``FindingValidationError`` / ``validation``
   * - Invalid URL, token or timeout
     - ``FindingConfigurationError`` / ``configuration``
   * - Expired/unauthorized token (401) or forbidden operation (403)
     - ``FindingAuthorizationError`` / ``authorization``
   * - ES rate limit (429)
     - ``FindingRateLimitError`` / ``rate_limit``
   * - ES 5xx or connection/transport failure
     - ``FindingUnavailableError`` / ``unavailable``
   * - HTTP timeout, or a gateway 502/504 in gateway mode
     - ``FindingTimeoutError`` / ``timeout``
   * - Unexpected status, malformed success, missing ID, credential echo
     - ``FindingAPIError`` / ``response``

Errors retain the HTTP status when available, but not ES response bodies or
upstream transport exceptions. Tokens are excluded from errors and results.
Payload validation failures occur before any HTTP call. The SDK does not refresh
tokens. Standalone ``soar.create_finding`` and ``soar.create_findings_bulk`` calls
perform no automatic retries, and classic polling is unchanged.

Runtime-selected direct ``@app.on_es_poll()`` retries failed finding creation for
``rate_limit`` (429), ``unavailable`` (5xx or transport errors), and ``timeout``.
There are at most three attempts per finding in each batch, with a one-second
pause before the first retry and a two-second pause before the second retry.
Only findings still failing with one of these errors are retried; successful
findings and other failures (including validation and 401/403) are not replayed.
The final outcome for each finding is reported once. After these attempts, any
remaining failures are skipped and the batch checkpoint is committed, even if
every finding failed. An all-failed action still reports an error for visibility;
this does not roll back its checkpoint.

These retries reuse the prepared payload and successfully uploaded attachment
IDs in memory. They do not request more upload targets, reupload files (including
failed uploads), or retry linking. Only successfully uploaded attachments are
referenced, and association is queued once for the final successful results.
No retry state is persisted: a new execution or scheduled poll can upload files
again if it replays an uncommitted batch.

For keyed direct ES creation, yield a ``Finding`` with a stable
``source_record_id`` from the source system. Include the source namespace if
IDs can repeat across mailboxes or folders on the same asset. The SDK derives
the same key for that record and asset across automatic retries, scheduled polls
and manual polls. Direct callers can also supply a UUID as ``idempotency_key``
to ``soar.create_finding`` and reuse it when replaying that logical request.
Without a source record ID, the decorator creates a random key for the automatic
attempts in the current run. A later run generates a new key.

The SDK sends this UUID as ``source_event_guid`` in the JSON body. This
protection requires an ES version that supports the field. A replay requires
read access to the finding's queue. ES returns the original finding ID and
creation time and preserves the original attachment references. Requests on
older ES versions and replays that use a different GUID can create duplicates.
Attachment reservation protects file reservation independently.

The IMAP connector uses the selected mailbox's ``UIDVALIDITY`` and message UID.
Gmail and Microsoft 365 use mailbox-scoped message IDs. Microsoft 365 requests
immutable IDs for new checkpoints and preserves the Graph ID format of existing
checkpoints. A move can change the default Graph ID or the EWS ItemId and give
the item a different key. Connector builds with the older SDK need an upgrade
for deduplication across runs.

Compatibility and Verification
------------------------------

This API is introduced after SDK 7.1.3; use a released SDK containing this
feature. Gateway transport requires the first release that contains
``ES_RUNTIME_TRANSPORT_PROTOCOL``. Release automation assigns the version. The models and schema tests
target ES OpenAPI version 8.8.0 at the source revision recorded in the test fixture.
Compatibility with ES 8.2 or other releases is not implied: verify their public
findings contracts before declaring support. Python 3.13 and 3.15 follow the SDK's
support policy.

Local schema tests check serialized requests against the copied ES schema;
HTTP tests check IDs, mixed batch outcomes, errors and secret handling. Polling
tests compose attachment reservations and uploads with finding creation,
per-file outcomes and queued links.
Runtime action-data delivery and end-to-end ES attachment behavior require
integration testing against the deployed SDK and ES versions. The classic
models and proxy API remain available;
the direct methods adapt the supported legacy payload shapes internally.

.. automethod:: soar_sdk.abstract.SOARClient.create_finding
   :no-index:

.. automethod:: soar_sdk.abstract.SOARClient.create_findings_bulk
   :no-index:

.. autoclass:: soar_sdk.models.es_finding.CreateFindingRequest
   :members: to_dict

.. autoclass:: soar_sdk.models.es_finding.CreateFindingResponse

.. autoclass:: soar_sdk.models.es_finding.FindingCreateResult
   :members: success
