* Feature: Breaking: Direct ES finding creation now uses the ingestion bundle's
  gateway transport when the bundle offers one. In that mode
  ``OnESPollParams.access_token`` is ``None`` instead of a ``SecretStr``, and
  ``OnESPollParams.base_url`` is the bundle-provided Splunkd origin rather than the
  credential's endpoint, because the sandbox no longer holds an ES credential. To
  migrate, create findings with ``soar.create_finding`` or
  ``soar.create_findings_bulk``; connector-owned direct ES calls that need the old
  token have no SDK-side replacement in gateway mode. The gateway rejects findings
  whose serialized request body exceeds 1 MiB with HTTP 413, reported as a
  validation failure that is not retried (the same status can also follow a write
  that already ran). Gateway ``502`` and ``504`` responses are reported as
  ``FindingTimeoutError``, an unknown outcome. Classic SOAR, older bundles and
  bundles without the gateway keep their existing behavior. Releases that contain
  the ``soar_sdk.apis.ES_RUNTIME_TRANSPORT_PROTOCOL`` marker are the first to use the
  gateway transport.
