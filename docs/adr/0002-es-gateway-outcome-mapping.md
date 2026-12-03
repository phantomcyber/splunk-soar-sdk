# 0002. Map gateway outcomes from HTTP status, and amend the "unknown vs did-not-run" criterion

- Status: accepted
- Date: 2026-12-02
- Supersedes: —

## Context

The bundle turns every gateway failure into an HTTP answer: 503 means not sent, 502 and 504 mean the
write may have run, ES statuses pass through, and the 1 MiB request limit gives 413
(`es_poll_api.py:73-85`, `:401-426`). A 503 from ES itself has the same status as a gateway not-sent
503, and a Relay 413 can follow an executed write. The ticket requires unknown outcomes to be distinct
from did-not-run. The SDK retries `unavailable`, `timeout` and `rate_limit` with one idempotency key
(`_es_poll.py:117-148`).

## Options considered

1. **Status-based mapping now (chosen).** In gateway mode only: 502/504 raise
   `FindingTimeoutError(status_code=...)` (unknown); 503 stays `FindingUnavailableError` with no claim
   either way; 413 stays validation and is not retried. The poll keeps the earlier unknown row when later
   attempts fail. The ticket criterion is amended to say what status alone can prove.
   Two rules stay separate: the **latest** attempt decides retry eligibility (only `rate_limit`,
   `unavailable`, `timeout` retry), while the **earlier unknown row** decides final failure reporting.
   504 then 403 therefore stops after two attempts and reports `timeout` (status 504); a later success
   supersedes the saved row and returns its finding ID. Remapping 502/504 changes the reported error
   code, not the retry limit (three attempts, one idempotency key).
2. **Typed outcome signal.** The bundle adds a header or body field that proves not-sent, and the SDK
   reads it. Exact, but a coordinated cross-repo change; it moves the size to L.
3. **Keep today's mapping (every 5xx is `unavailable`).** Retries are unchanged (both `timeout` and
   `unavailable` retry), but an unknown write is indistinguishable from a not-sent failure in reporting,
   which fails the ticket's distinction. Rejected.

## Decision

Option 1. The decision covers both `UNAVAILABLE` cases the bundle produces: a marked not-sent failure
becomes HTTP 503 and is reported as `unavailable`; an unmarked one becomes HTTP 502 and is reported as
`timeout` (unknown). The ticket amendment states both classifications explicitly, so accepting D1 at
Gate 2 approves both. 413 stays a validation failure and is never retried: it can be the local 1 MiB rejection
(nothing ran) or a Relay size failure after execution, status alone cannot tell, and retrying a possibly
completed write would add two more attempts, which is the worse error.

GREEN for the status mapping, and for the gateway-unknown attempt tracking that depends on it, is blocked
until the user accepts the amendment, the draft is posted to AR-2436 after explicit confirmation, and the
comment URL is recorded (plan decision D1). If the amendment is declined **or** the comment is not posted,
switch to option 2, re-size to L and return to discovery and planning. Pre-POST transport failure recovery
is independent of D1.

## Consequences

- The criterion is only partly met by status alone: 503 is not proven did-not-run.
- Direct-mode classification is unchanged (the omitted-value default).
- A final unknown outcome (for example 504 on all three attempts) means a finding may have been created
  without a returned ID: uploaded attachments stay unlinked and the checkpoint still advances without
  replay (existing policy, not redesigned here). Reusing the idempotency key only protects a retry from
  duplication if ES honors `source_event_guid` and the queue is readable for deduplication; that
  dependency is documented, not assumed.
- 413 is ambiguous and documented as such; both forms are reported as validation and neither is retried.
- A follow-up with the bundle owner can replace the status heuristic with a typed signal.
