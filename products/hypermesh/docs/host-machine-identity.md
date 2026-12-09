# Host machine identity v1

Owner device-code login authorizes initial enrollment only. Once that request is
completed, the host binds a separate Ed25519 public key using its enrollment
credential and proof of possession. The private key stays on the host, separate
from WireGuard. No owner access token or refresh token is persisted for operation.

`POST /api/v1/hypermesh/agent/identity/bind` requires the existing enrollment
bearer plus a signed proof. A competing public key cannot replace a bound key;
retrying the same binding with a fresh proof recovers a lost response.
`POST …/identity/token` uses only the signed proof, without a browser or bootstrap
bearer. Both are exact edge allowlist entries, not a public route prefix.

## Protocol and authority

Proofs include protocol version 1, registration UUID, device UUID, a 32-byte
random nonce as lowercase hex, base64 Ed25519 public key, integer Unix issue time,
base64 signature, and optional `next_public_key`. Sign these UTF-8 fields separated
by a single newline, with no trailing newline:

```
hypermesh-machine-identity-v1
tenant UUID
device UUID
registration UUID
AIuditor authority ID
control-plane ID
public key
issued_at decimal
nonce
next_public_key (empty unless rotating)
```

AIuditor accepts at most 60 seconds of clock skew and consumes each proof once.
Replay state, public keys and opaque token hashes are persisted atomically under
an AIuditor-owned identity row lock and tenant RLS. Valid replay records are never
evicted to make room; excess issuance returns 429. The row retains at most 128
live nonces and 32 live token hashes. No bearer token or private key is stored.

Access tokens expire after ten minutes. Fresh SQL checks enforce tenant activity,
completed registration, device binding, enrollment/retirement and device bans on
every use. An identity is not certification or permission to sell. Workload pulls
and scorecards require accepted intake and green certification; existing route
checks continue to control scheduling, leases and other operations. Changes in
server approval apply without changing the machine identity or logging in again.

Once bound, the old `hm_dev_` credential is rejected by onboarding and registered
host runtime APIs except the read-only signed-update download door. That door
lets an older installed agent fetch its replacement (including after rollback);
it cannot dispatch work or mutate the host, and retirement/bans still apply. The
bootstrap can also recover the same initial public key binding with proof of
that private key. It cannot change the key or bypass
rotation. Existing unbound hosts and legacy enroll-token hosts keep their current
behavior until migrated. Machine tokens cannot become tenant/user sessions.

## Rotation and recovery

The host renews before token expiry and proposes a new key after 30 days. It saves
the replacement key privately **before** contacting the plane. The plane keeps the
previous key usable for 24 hours; retrying an already committed rotation does not
extend that window, and a previous key cannot select a different replacement.

After interruption the host first tries its saved pending key. If the plane had
already committed it, renewal succeeds even after the overlap ended. Otherwise
it submits the pending replacement signed by the current key. Installer and
agent share a locked, atomic private checkpoint. A rejected cached token gets
one automatic renewal attempt; failures never trigger user OAuth or downgrade to
the retired bootstrap bearer. Retirement invalidates existing access tokens and
future renewal; a different owner/network requires an explicitly authorized fresh
registration and new local identity, not a silent rebind.

## Deployment and verification

Deploy owner migrations `aiuditor_0054_machine_identity` and
`hypermesh_0055_machine_identity`, AIuditor, Hypermesh and edge routing before
the host release. The existing internal service credential supports the single
local deployment. Hypermesh stores only a bound marker; public keys, nonce history
and credential hashes live in AIuditor's private table. Schema downgrade is
refused because deleting bindings would resurrect retired bootstrap authority.

Tests cover signatures, retargeting, expiry, replay, bounded issuance, rotation,
response loss, concurrent binding, current retirement/ban checks, and authority
changes without reauthentication. PostgreSQL tests apply the real owner chain.
Host tests cover private checkpoints, concurrent callers, lost binding/rotation
responses, process restart and automatic renewal. Physical AGX acceptance remains
to be performed after deployment.


## Federation and contract credentials

`AIUDITOR_ID` identifies an authority; `HYPERMESH_CONTROL_PLANE_ID` identifies
an enrollment attester. Proofs sign both IDs and the tenant/host/registration.
The default `local` IDs are for one deployment only; configure unique stable IDs
before federation. Never change an ID to repair an authentication failure.

On each AIuditor, secret `AIUDITOR_CONTROL_PLANE_TOKENS` is a JSON map from
control-plane ID to a distinct internal token. On Hypermesh, secret
`AIUDITOR_IDENTITY_AUTHORITIES` maps each authorized authority ID to an object
with `url` and `token`. Neither registry comes from request URLs or host input.
Without registries, only the existing local `AIUDITOR_INTERNAL_TOKEN` trust
relationship is accepted. Compose forwards the registries only to their owning
services. Configure their source in the environment matrix when adding peers.

Several authorities can bind the same host registration independently. Host
peer checkpoints use independent delegation keys and rotation state, retaining
the same device identity. Revoking one authority's row does not revoke another.
An authority outage does not invalidate an active credential from another peer.

`POST /api/v1/aiuditor/machine/contract-token` accepts a proof with a signed
`contract_id` appended after the normal proof fields. It requires a signed,
unexpired contract bound to the host's active connection in the attesting plane.
The resulting `hm_ct_` credential expires within ten minutes or at contract end,
whichever comes first. `/contract-introspect` checks the exact contract, current
connection and revocation state on every call. A contract credential cannot
become a management credential. `/revoke` permanently revokes that authority's
host binding with its management and contract credentials, and disables the
plane's host connections for the device. Hypermesh calls it on every configured
authority when a host is retired or replaced. Only authenticated control-plane
callers can use these APIs.
Hypermesh relays contract proof issuance through `/agent/identity/contract-token`.

### Remaining integration boundary

This change installs durable onboarding/agent authentication and implements the
contract credential APIs and host client. The current workload dispatcher still
uses its existing lease/ticket protocol. Multi-authority workload fanout and
consumption of the new contract credentials by that dispatcher are not enabled
by this change. Do not describe this as a completed multi-control-plane network
or remove existing lease/ticket authorization. That cut must bind each delivered
job and result to its issuer, contract and lease and preserve independent retry,
revocation and capacity arbitration on the host. Renewals go directly to AIuditor's exact `/api/v1/aiuditor/machine/renew`
endpoint, including rotation. The bound checkpoint retains that endpoint, so
renewal needs neither Hypermesh enrollment service nor browser login. For remote
authorities, `public_url` in the trusted authority registry selects the HTTPS
AIuditor origin; without it, the local edge routes directly to AIuditor. Actual
work continues to require its existing scheduling/control-plane services.

### Re-enrollment review fixes

An enroll-token replacement uses its new immutable device ID as the signing
context when no browser registration exists. The plane attests the current SQL
credential, tenant activity, model-host role and non-retired/non-banned state
before asking the AIuditor to bind the replacement key. This does not fabricate
browser approval or transfer certification. Runtime checks introspect that signing
context; an already-bound replacement cannot fall back to its bootstrap bearer.
Deploy this backend support before the companion host build.

AIuditor connection creation records an authenticated `X-Control-Plane-ID` (with
its matching trusted internal token), and SQL persistence retains that identity.
Unattested connection creation keeps the existing `local` namespace. An optional
`control_plane_id` body field must equal the attested plane (or `local` when
unattested). Contract credentials remain scoped to the owning plane, connection
and contract.

Identity routes use the request's database session when the SQL middleware
provides one, rather than opening a second pooled session. The edge keeps the
anonymous identity routes (`/aiuditor/machine/renew` and the Hypermesh
`/agent/identity` bind, token, contract-token, configuration and authorities
routes) on its rate limiter. An authority other than this plane's own AIuditor
must set `public_url`; otherwise `/agent/identity/configuration` returns 503
rather than a renewal path the edge would send to the wrong authority. Those
routes share one limiter bucket per client address regardless of the claimed
tenant, and idle limiter keys expire. Hypermesh bounds machine-token checks per
host (eight concurrent, 30 rejected tokens a minute) before fanning out to the
authorities; beyond that it answers 429 until the window passes.
