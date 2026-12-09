# Phone machine enrollment v1

Plane owns `/api/v1/hypermesh/client-machines`; AIuditor owns signed credentials.
Phones use separate PostgreSQL rows with tenant RLS. They do not create model
hosts, consume hardware classes or change selling state. Android and iOS use the
existing native owner sign-in client and tenant-bound session for initial approval
and explicit revocation only. The owner session is not a machine credential.

Before sending an enrollment request, the app persists fresh Ed25519 and WireGuard
private keys plus UUID request/device identifiers in its native secure store.
`POST /client-machines` accepts those identifiers, `platform` (`android` or `ios`),
`public_key` (Ed25519) and `wg_public_key`, both canonical base64. Authorization is
the current owner session with `X-Tenant-ID`. Current tenant/member/ban checks are
required; host group membership is not required. The returned public record binds
request/device/tenant, keys, platform, authority/control-plane IDs and
`client_policy=owner-attested-v1`. No private key or bootstrap bearer crosses this
API. Retry the identical enrollment after response loss; changes are refused.

`POST /bind` and `/token` accept the existing signed machine Proof and tenant
cross-check. Initial binding requires the exact approved public key. Every call
rechecks the original current owner and device, then uses AIuditor's internal
client-bind/client-token policy. Proofs bind the tenant, device, request, authority,
control plane, timestamp, nonce and optional replacement key. Signature verification,
nonce replay refusal, 600-second tokens and key rotation remain AIuditor-owned.
Never resend a consumed proof: after response loss create a fresh nonce with the
same persisted key and identifiers. Persist the pending replacement key before
rotation; retain both until the authority acknowledges the new public key. The
existing 24-hour overlap permits recovery, including renewal with the new key.

Persist private keys and any retained credential only in the native secure store.
If the store is unavailable, stop. Losing keys requires explicit owner revocation
and a fresh enrollment; no plaintext fallback or reconstruction is provided.
`POST /{device_id}/revoke` commits local refusal before remote revocation and may
be safely retried. Retired identifiers and keys cannot be silently reactivated.

Authenticated services use `POST /introspect` with the internal service credential,
tenant cross-check, device/request IDs and SHA-256 token digest. Plane rechecks
current owner/device authority and AIuditor expiry/revocation before returning
owner/device bindings. Responses are not cacheable. Client tokens do not authorize
host operations, direct AIuditor renewal, paid work or arbitrary service calls.
Conductor operation/session authorization and WireGuard peer provisioning remain
separate contracts. Enrollment alone is not network reachability or execution.

AIuditor must advertise the client policy through `client-configuration`; older
runtimes fail closed rather than issuing host credentials. Running services follow
the moving TEST channel; no matching build or manual version pin is required.

Proof exchanges have process-local source-IP and tenant budgets and a bounded concurrency cap before storage access. They do not hold an enrollment row lock across authority calls; a second binding check prevents concurrent revocation from restoring a client. Revocation calls AIuditor's policy-specific `client-revoke`, which cannot disable host identities or connections.
