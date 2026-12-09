# Native feedback identity

`POST /api/v1/hypermesh/agent/feedback/identity` is disabled unless
`FEEDBACK_IDENTITY_ENABLED=true`. No deployment enables it by default.

The request uses the existing enrolled-machine bearer credential and tenant
header, with JSON `version: 1`, `device_id`, and a nonzero UUID `request_id`.
Other fields, including caller-selected ownership, are refused. Bootstrap,
user-session and crash-only credentials are not accepted by this adapter.

Every call checks current machine authority through `runtime_identity`, requires
the exact requested device, and reads the completed registration's canonical
owner. The response contains only `version`, `request_id`, `tenant`, `device`
and `subject`, with `Cache-Control: no-store`. Revocation, wrong-device scope,
invalid owner and unavailable authority fail closed. This path is independent
of crash consent and crash configuration.

This response is an authenticated identity observation for a future trusted
exchange calling Plane directly. It is not signed, is not an intake credential,
and must never be accepted from a client as proof of identity. It does not grant
intake membership, consent, submission or reviewer permissions. General machine
credentials must stay at Plane; the scoped grant below binds issuer, audience, short expiry and correlation ID.
OIDC phone composition and native sending remain client-side work. No collection or forwarding is enabled.

## Scoped grant

`POST /api/v1/hypermesh/agent/feedback/grant` takes the same request and fresh
machine authority. It additionally requires `FEEDBACK_GRANTS_ENABLED=true`,
`FEEDBACK_GRANT_ISSUER` (the configured HTTPS issuer identifier), and a dedicated
Ed25519 PKCS8 PEM at `FEEDBACK_GRANT_PRIVATE_KEY_FILE`. It returns a
`hm_feedback_`-prefixed EdDSA JWT with a 60-second lifetime, fixed audience
`hypermesh-feedback-v1`, `token_use=native-feedback-v1`, canonical `sub`,
`tenant_id`, `device_id`, and the request UUID as `jti`. Responses are no-store.
The general machine credential is never embedded in or forwarded with the grant.

Spanopticon must explicitly configure this issuer and its separate public key.
The grant is reusable within its short lifetime for consent read/write and
report submission only. It grants no membership, consent, reviewer, export or
admin authority. Intake still checks its current membership and device consent
on each operation. Revocation stops new grants; an already issued grant may
remain usable for at most 60 seconds. Consent revision and report idempotency
remain intake responsibilities. This is not an exact-report authorization.
Both switches remain off and no key or issuer is provisioned by this change.
