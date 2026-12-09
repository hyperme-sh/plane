# Crash registration identity

`POST /api/v1/hypermesh/agent/crashes/identity` is disabled unless
`CRASH_REGISTRATION_IDENTITY_ENABLED=true`. No deployment enables it here.
The Host uses its existing enrolled machine credential only with Plane and
its tenant/device claim. Plane checks current enrollment, revocation and the
completed owner registration on each request, then returns the canonical owner
subject and a caller nonce. Bootstrap, user and ingest credentials are refused.
The endpoint grants no upload, export, deletion or project-creation authority.

The backend must match the returned tenant/subject/device to its declared project
and bind the approved event ID, original UTC time and payload hash. Machine
identity attributes the assertion to an enrolled machine; it is not physical
crash attestation or a trusted clock. Raw dumps stay local. Collection and digest
activation remain disabled. The Hypermesh client owns the remaining broker integration.

## Crash-only grant exchange

Host sends its general machine token only to its configured Plane origin at
`POST /api/v1/hypermesh/agent/crashes/grant`. The body binds request_id, device_id,
event_id, captured_at and payload_sha256. After the same current identity checks,
Plane returns an `hm_crash_` grant with a fixed crash-only audience and 60-second
expiry. This prefix cannot authenticate normal machine APIs. The broker sees only
this exact-event grant, never the general machine token.

`CRASH_REGISTRATION_GRANT_KEY` is a private 256-bit lowercase hex key dedicated to
this broker, shared only with its `registration.grant_key`. HMAC-SHA256 covers the
fixed domain plus base64url canonical JSON. This key grants no Plane machine,
export or deletion authority. Missing key or disabled identity configuration
refuses exchange. Backend registration is idempotent only for the same immutable
event/time/hash; a replay cannot extend retention or register another payload.

## Portal backend session attestations

`POST /api/v1/hypermesh/agent/crashes/browser-grant` is a separate default-off
contract for Portal #190. It requires `PORTAL_CRASH_GRANT_ENABLED=true`, a dedicated
256-bit lowercase hex `PORTAL_CRASH_GRANT_KEY`, and `PORTAL_CRASH_BACKENDS`, a JSON
list of exact `{tenant, device, issuer}` triples. No values are provisioned here.
The existing enrolled-machine identity switch and current owner/revocation checks
also apply. Native grants and their signing key are unchanged.

The explicitly trusted Portal backend authenticates the browser session, derives
its tenant, canonical subject and issuer server-side, and attests those facts.
Plane authenticates the enrolled backend, not the browser directly. It permits
only the configured tenant/device/issuer tuple; a normal enrolled host has no
browser attestation authority. Portal must refuse a session whose tenant differs
from the enrolled backend tenant. An authenticated user token alone cannot call
this endpoint. General machine credentials never reach browser JavaScript or the
registration broker. The subject is the browser account, not the machine owner;
both are bound separately in the resulting grant.

The request contains version, backend device_id, request_id, subject, issuer,
session_sha256 (a server-derived session binding), session_expires_at, action and
command_sha256. The action is exactly `consent-read`, `consent-write` or `report`.
Hash the exact UTF-8 command bytes; do not reserialize them between granting and
forwarding. Every operation requires a new grant. The `hm_web_crash_` prefix,
`hypermesh-portal-crash-v1` audience/domain and dedicated key separate it from
native grants and all general APIs. Expiry is at most 60 seconds and never after
the attested session expiry. Neither a grant nor its issuance records consent or
authorizes a report without the broker's current consent revision check.

Infra must verify the complete grant, exact action/hash and its own declared
backend binding before consent or report operations. Portal's synchronized
category consent, broker storage and web forwarding are separate dependent
changes. This grant does not enable capture, a destination, project creation,
provisioning, export/deletion or deployment activation. The Azure canary path is
unaffected.
