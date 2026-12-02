# 0003. Expose `access_token = None` in gateway mode

- Status: proposed
- Date: 2026-12-02
- Supersedes: —

## Context

`OnESPollParams.access_token` is documented as a `SecretStr` credential (`docs/es_findings.rst:111-122`,
`on_es_poll.py:246-275`). In gateway mode the sandbox holds no ES credential, only the bundle's
placeholder, and `base_url` is the bundle-provided Splunkd origin. Connectors that use the token
directly cannot work in gateway mode either way, so the release is breaking regardless of the value.
The attachment reference origin check depends on `base_url`.

## Options considered

1. **`None` (chosen).** Within the declared `SecretStr | None` type (`params.py:265-268`, annotation
   unchanged). Safe presence checks keep working; an unguarded dereference fails locally and loudly; no
   credential-shaped value exists.
2. **The placeholder as a `SecretStr`.** Its benefit is value-shape compatibility: existing attribute
   reads and unwraps keep working. But the string cannot authenticate, so connector-owned HTTP code can
   mistake it for a usable credential and fail with confusing 401s, and it blurs the placeholder guard in
   ADR 0001.
3. **Raise on access.** The existing `access_token` property getter could raise when the decorator has
   determined gateway mode (the getter would have to tell gateway mode apart from other cases where the
   token is absent). It reports the missing credential immediately, but ordinary reads and presence
   checks would raise too, which breaks connectors that already handle `None`.

## Decision

Option 1; `base_url` stays the context origin. Release as `feat!:` with a `BREAKING CHANGE:` footer and
one `Feature: Breaking:` fragment with migration guidance (use `soar.create_finding` or
`create_findings_bulk`); the user may choose option 2 at Gate 2 (plan decision D2) without changing the
release classification.

## Consequences

- Runtime impact by caller: connectors that already handle `None` may need no change; connectors that
  require a usable token lose that capability; connectors that build ES URLs from `base_url` see the
  bundle-provided Splunkd origin instead of the credential's endpoint, a separate compatibility change.
- The annotation is unchanged, so type checkers show no new diagnostic; the change is a runtime one.
- Migration: create findings through `soar.create_finding` / `create_findings_bulk`. Other connector-owned
  direct ES calls that need the credential have no SDK-side replacement in gateway mode.
- Documentation, ticket and the changelog fragment must state the `access_token` and `base_url` changes.
