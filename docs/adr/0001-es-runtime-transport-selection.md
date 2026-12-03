# 0001. Select the ES runtime transport by the source of the resolved context

- Status: accepted
- Date: 2026-12-02
- Supersedes: —

## Context

AR-2436 makes the SDK's direct ES finding path use the gateway runtime transport when the
automation-executor bundle offers one. In gateway mode the bundle's `get_es_context()` returns the
Splunkd origin and the reserved placeholder token `es-gateway:placeholder`, and
`get_es_transport()` returns a fresh `httpx2.BaseTransport` per call that drops `Authorization`
(soar-services `ar/AR-2179-relay-es-gateway`, `es_poll_api.py`; unmerged). Without the gateway the
bundle returns a real endpoint and token and `get_es_transport()` returns `None`. Older bundles have
no `get_es_transport`. Classic SOAR has no bridge. Adapters can override
`SOARClient._get_es_finding_context` (`abstract.py:115-125`) to supply their own destination.

The bundle opts in through a public protocol marker: `soar_sdk.apis.ES_RUNTIME_TRANSPORT_PROTOCOL = 1`,
an `int` in a module with no imports (so `httpx2` stays a lazy import). The bundle reads it from
`sys.modules["soar_sdk.apis"]` (`es_poll_api.py:331-340`) and only then returns the placeholder context
and a transport; without the marker the bundle's behavior is the bundle's own (the SDK never
selects a loopback path). The marker must therefore ship in
the same release as transport selection: a marker without selection would hand the placeholder to a
direct client, and selection without the marker would never be used.

The hard constraint is that the placeholder must never be sent as a bearer token by a direct client,
and that transport selection leaves every existing mode's direct-client behavior, including client
construction, cleanup and error propagation, as it is today (`_es_findings.py:60-79`, `:154-398`,
`_es_poll.py:117-148`). Context-resolution error handling is a separate, related change (plan item 8).

## Options considered

1. **Pair by hook identity.** Add a new overridable hook for the transport factory and decide from
   whether the context hook and the factory hook are stock or overridden. Even with the same
   placeholder guard as option 2 (which would stop the send), a `super()`-delegating override is
   indistinguishable by identity from an adapter-owned context, so it would fail instead of reaching the
   gateway; keeping delegation working needs extra coordination between two hooks, and each such patch
   added another combination to the matrix. Rejected.
2. **Pair by the source of the resolved context (chosen).** The stock lookup marks its result with a
   private `_BridgeContext` type; a private `_transport_factory_for(context)` returns the bridge
   factory only for that exact type and a bridge exposing `get_es_transport`. The public create
   methods compute it before unpacking the context and hand it to the private helpers.
3. **Always use the bridge transport when present.** Rejected: the bridge transport forwards
   only the request path to the bundle's configured stack, so it would ignore an adapter's own destination
   and could send that adapter's write to the bundle's stack.

Option 2 comes with a fixed contract:

- **Factory outcomes** (`_acquire_transport`), for operations with a resolved ES context (classic SOAR,
  with no bridge module, keeps the proxy path and never looks up a transport): `get_es_transport` absent
  or not callable ⇒ no factory, direct; the factory returns `None` ⇒ direct fallback (a gateway-capable bundle in
  a cell without the gateway); it returns an `httpx2.BaseTransport` ⇒ gateway mode; it raises or returns
  anything else ⇒ the sanitized `FindingConfigurationError` subclass `_RuntimeTransportError` ("ES polling
  runtime could not be loaded."), no cause or context, nothing sent.
- **Placeholder guard:** at the direct-client boundary, a token equal to the reserved placeholder
  (`str` or `SecretStr`) is rejected with a sanitized configuration error. This applies to a context that
  lost its marker (repacked) and to a bridge context whose factory returned `None`. A repacked context
  that carries a real token keeps the direct path. The exception type matters: with no factory selected the
  create path raises a plain `FindingConfigurationError`; when a factory was selected but returned `None`
  the rejection is the private pre-POST `_RuntimeTransportError`, so the poll retry loop preserves earlier
  rows exactly as for a failing fresh factory. In both cases the `on_es_poll` decorator returns a failed
  `ActionResult` before the generator runs and never exposes the placeholder as `access_token`.
- **Decorator probe:** `on_es_poll` applies the same context-source selector and the same factory
  validation to the context it resolved, before the generator runs. A valid probe transport is closed
  immediately with cleanup errors suppressed (no client is created); a raising or non-transport factory
  returns a sanitized failed `ActionResult` and the generator never runs. In gateway mode it sets
  `access_token` to `None` (ADR 0003).
- **Ownership and lifecycle (create operations):** one transport is acquired only when at least one item is sendable and is
  owned by exactly one client. The SDK owns the transport until client construction succeeds: if
  construction fails, the transport is closed exactly once, a secondary close error is suppressed, and a
  sanitized pre-POST `_RuntimeTransportError` is raised (interruptions are re-raised unchanged after
  cleanup). A shared setup failure aborts the initial bulk call before any write; a
  retry-time gateway transport setup failure is the private pre-POST `_RuntimeTransportError`, which the
  poll retry loop catches (only that subclass; a retry-time context-hook `FindingAPIError` and direct-mode
  client setup failures keep today's propagation and checkpoint rollback) so earlier rows still reach result processing, attachment linking and the checkpoint (otherwise
  a later poll could recreate completed writes). In gateway mode cleanup errors are suppressed so they
  cannot replace a send error or discard a received response; in direct mode cleanup errors propagate as
  before. Direct mode otherwise runs the existing code verbatim.

## Decision

Option 2 with the guard and the ownership rules above (plan items 2-4, 6 and 7).

## Consequences

- The only public addition is the protocol constant; method signatures and exception classes are
  unchanged, and the factory is not an adapter extension point.
- `super()` delegation keeps working and stays gateway-paired; adapters with their own context stay
  direct; repacking the bridge context while keeping the placeholder fails closed, with a real token it
  stays direct.
- One behavior change in direct mode: a literal reserved placeholder token is rejected with a
  sanitized configuration error. It was never a usable credential.
- A factory-present bundle that falls back (`None`) no longer builds a client for an all-invalid
  batch, which would never have sent.
- The decision depends on the bundle contract above; if the placeholder or marker changes the SDK
  constant must follow.
