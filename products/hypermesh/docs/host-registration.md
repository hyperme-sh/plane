# Automatic host registration

## Completed: control-plane request, browser approval and device creation

The installer can register a real device without a placeholder, copied portal
token, supplied organization ID, or manual device-ID matching. The installation
request is durable in PostgreSQL; the approved identity is bound to the verified
subject's host organization from migration 0051. Migration 0052 adds forced RLS
and a composite organization/tenant foreign key for registration requests.

The server/dashboard workflow and the host package's device-login integration
are complete ([host #80](https://github.com/FyberLabs/hypermesh-host/pull/80)).
The host saves fresh keys, approval state and the assigned identity with recovery.
Authenticated onboarding checks are described below. Certification orchestration
and service activation remain pending. Do not manually create the activation
marker. AGX-1 physical acceptance remains pending.

## Protocol

All routes are under `/api/v1/hypermesh/host-registrations`. They require a
verified tenant-session JWT obtained through the existing host grant and tenant
switch after Keycloak device login. Send `X-Tenant-ID` matching the session.
Raw Keycloak tokens, API keys, internal credentials and smoke sessions do not
authorize this workflow.

1. The native installer (`azp=hypermesh-native`) privately persists a fresh
   request UUID, WireGuard key pair and random `hm_dev_` credential **before**
   calling `POST /host-registrations`. Generate the device secret with at least
   192 bits of randomness. Send its SHA-256 hex digest and eight-character
   credential prefix (the first eight characters after `hm_dev_`), never the
   plaintext secret or private key.
2. The create body contains `request_id`, `host_name`, `class_id`,
   `wg_public_key` (canonical base64), `device_secret_hash`,
   `credential_prefix` and `hardware`. Hardware contains `profile`,
   `architecture` (`arm64` or `amd64`), `cpu`, `gpu`,
   `system_memory_bytes` and `model_memory_bytes`. Reports are bounded evidence,
   not certification. The requested class must already be configured by the
   platform; arbitrary new class/profile admission is not implemented here.
3. Open the returned relative `approval_path` on the configured dashboard
   origin. The dashboard shows the actual installation name, reported hardware,
   requested class, expiry, status and next action. The owner explicitly sends
   `POST /{request_id}/decision` with `{"decision":"approve"}` or
   `{"decision":"deny"}`. Only a `controlplane-frontend` session for the same
   identity and tenant can decide. Native sessions cannot self-approve.
4. The installer polls `GET /{request_id}` with its native tenant session.
   Requests expire after 15 minutes. After approval it calls
   `POST /{request_id}/complete` and privately records the returned device UUID.
   No enrollment secret is returned: the installer already holds its credential.
5. Completion creates one enrolled, paused, uncertified model host. Hardware intake is
   pending, certification has never run, and there is no live model or certification job
   created by this endpoint. The device becomes visible through normal host
   reads, including on other replicas. Preflight/certification orchestration and
   activation are the next installer integration task.

Responses are `Cache-Control: no-store` and omit public-key bytes, credential
hashes and all private material. The dashboard may display the SHA-256 public-key
fingerprint for support, but never asks the user to match it to a placeholder.

## Retry and lifecycle rules

- Repeating create with the same request UUID, owner and exact immutable body
  returns the original state. A changed body returns 409.
- Concurrent completion locks the request row. Device creation, the existing
  `hypermesh.device.enrolled.v1` event and completed status commit together.
  Commit failure is a retryable 503, never success with missing database state.
- The same transaction writes the enrollment event to the owner Postgres
  outbox. Its HTTP relay retries pending rows after restart and marks delivery
  only after acknowledgment. Duplicate delivery retains the original event ID;
  the consumer's Postgres inbox deduplicates it.
- Repeating completion returns the original device UUID without rotating keys or
  generating another event. After session expiry/restart, sign in as the same
  owner and retry the original request; do not silently generate new keys.
- Pending and approved requests expire; denied requests cannot be reapproved.
  A completed request can be recovered after its approval deadline.
- Removing a device makes its completed request retired. Completion returns 410
  rather than reviving it. Intentional reinstallation uses a new request and
  fresh keys and receives a new device UUID.
- Global WireGuard-key uniqueness includes other tenants and archived devices.
  Active host-name conflicts and key races return 409 and roll back the whole
  transaction; no failed device is added to the in-memory store.
- Every operation rechecks active tenant, user and host-group membership,
  identity-bound organization and user/group bans. Names, emails and hardware
  fingerprints are not used to adopt an existing device.

## Verification

Unit tests cover credential/client boundaries, smoke rejection, payload
validation and route mounting. PostgreSQL HTTP integration tests cover concurrent
completion and response loss, account/tenant isolation, immutable requests,
denial/expiry, retired devices and fresh reinstallation, cross-tenant key races,
commit failure, membership/bans, migration reapplication and forced RLS.
Scheduled owner outbox and inbox checks cover failed commits, retry and duplicate
delivery. PR unit contracts cover blocked-database and acknowledgment ordering.
Dashboard tests cover hardware display, explicit approval/denial, terminal states,
authentication and account-mismatch failures.

Relevant suites: `products/hypermesh`, `core/auth-service`,
`core/tests`, `core/e2e-tests`, and frontend Vitest/type checking. The shared
schema/auth changes also trigger the repository's full workspace CI policy.

## Completed: authenticated onboarding check

`POST /api/v1/hypermesh/agent/onboarding/check` uses the saved `hm_dev_`
credential and `X-Tenant-ID`. Browser/native user sessions, site credentials
and internal tokens cannot substitute for the device credential. The strict
body is:

```json
{
  "protocol_version": 1,
  "request_id": "THE_SAVED_REGISTRATION_UUID",
  "device_id": "THE_SERVER_ASSIGNED_DEVICE_UUID",
  "nonce": "64_LOWERCASE_HEX_CHARACTERS_GENERATED_FOR_THIS_CHECK"
}
```

These UUIDs come from private installer state; the operator does not copy or
match them. The request is read-only despite using POST: a nonce-bound response
avoids replaying a proxy-cached readiness result.

One fresh SQL query binds the selected tenant, hashed credential, device and
completed registration. Inactive tenants, retired/unenrolled devices, non-model
hosts and device bans are rejected. The live key, organization, host name,
class and credential hash must still match the immutable registration. This
does not use the process's marketplace/device cache and makes no database writes.

The response identifies `hypermesh-host-onboarding` protocol version 1 and
capabilities `device_identity_v1`, `readiness_snapshot_v1` and
`aiuditor_program_v1`. It echoes the
nonce and exact tenant/request/device/name/class binding plus SHA-256 of the
WireGuard public key. It reports current class availability, hardware intake and
certification states (`path_a_state` and `path_b_state`, to be renamed
`intake_state` and `cert_state`), sell posture, schedule hold and last observed heartbeat. Unknown stored
states become `unknown`; secrets, raw keys, hashes and organization identifiers
are omitted. Successful responses are `Cache-Control: no-store`.

This proves device-authenticated HTTPS application connectivity to the configured
plane and support for this protocol. The strict AIuditor program result below
additionally checks the configured backend. It does **not** prove a host-to-AIuditor
data path, WireGuard handshake, GPU/model fit or benchmark completion. It does not
write a heartbeat, clear holds, enqueue jobs, start services or change selling.
`activation_allowed`, `selling_allowed` and `tunnel_verified` are always false
in version 1; even a preexisting green certificate is not activation authority.

HTTP 401 means the credential/registration binding is unavailable or invalid;
403 means the tenant/host is not allowed; 409 means the live identity changed;
410 means it was retired; 422 means incompatible request data; 503 means SQL
state was unavailable. Retry a transient check using the same saved identity and
a fresh nonce. An old deployment without this route returns 404; it must not be
treated as successful compatibility.

Product tests cover the actual SQL scoping predicates, authentication boundaries,
uncached revocation reads, identity mismatch, redaction, read-only liveness,
nonce/protocol validation and route mounting. Existing Hypermesh-family
integration suites also run. These are not a live device/AIuditor acceptance run.

## Completed: strict AIuditor program readiness gate

After verifying the saved device identity, the onboarding route releases its SQL
session and probes the configured `HttpProgramClient`. The check uses existing
`AIUDITOR_SERVICE_URL`, `AIUDITOR_INTERNAL_TOKEN` and
`AIUDITOR_REQUIRED_WRITER` settings. It sends only the service token and verified
tenant header upstream; it never forwards the host device credential. The URL
comes from plane configuration, never host input.

The probe reads `GET /api/v1/aiuditor/meta`, then the authenticated
`GET /api/v1/aiuditor/suite?class_id=...`. Role/writer metadata must be consistent
and match the plane's required writer. A witness cannot satisfy this gate, even
under `any`; this onboarding step checks the authoritative program. Every suite
row must have a valid ID, the requested tenant/class, nonempty bounded pack and
catalog IDs, and no duplicate catalog membership. An empty suite fails. This
checks program membership, not supported runtime execution or certification.

There is **no local-suite fallback** here. Existing legacy job-selection fallback
behavior is unchanged and cannot satisfy this new gate. Both requests and their
bodies share one deadline of at most ten seconds; each body is capped at 64 KiB.
Redirects are refused, proxy environment settings are not inherited, and the
nonce is sent as a cache-busting query parameter with no-store/no-cache headers.
The internal service URL may use HTTP inside compose; the configured origin and
service authentication are its trust boundary. This is not proof of a direct
host tunnel or independent cryptographic attestation from AIuditor.

The nonce-bound response adds `aiuditor_program_state`:

| State | Meaning / next action |
| --- | --- |
| `ready` | Configured service accepted the scoped suite request and returned valid membership. Benchmark execution remains required. |
| `unconfigured` | No HTTP program client, invalid service URL/timeout, or absent internal token. Configure the existing settings. |
| `unavailable` | Connection, server failure, or total deadline expired. Check service health/network and retry. |
| `unauthorized` | AIuditor returned 401/403. Check the service token; do not replace device keys. |
| `writer_mismatch` | Wrong authoritative writer or witness endpoint. Review service URL and writer policy. |
| `missing_suite` | No suite for this tenant/class. A program operator must configure membership. |
| `invalid_response` | Unexpected status, redirect, malformed/oversized body, inconsistent metadata, or wrong tenant/class membership. Check deployed compatibility and program records. |

The device-authenticated response remains HTTP 200 when this backend gate is
blocked so clients can show the reason alongside other readiness gates. New
installers require `aiuditor_program_v1`, reject missing/unknown states, and
return failure unless it is `ready`. Deploy the plane change before the matching
host release. No heartbeat, job, certification, hold, enrollment or sell-state
mutation is performed.

Tests cover service-token/tenant/class binding, writer policy, missing or
mismatched suites, bad authentication, redirects, bounded/trickling responses,
a shared deadline across both requests, cancellation, and the distinction from
legacy fallback. Route tests prove invalid device credentials cannot trigger
the upstream probe. Changes remain in `products/hypermesh`, so workspace CI
selects `hypermesh-family`; physical AGX/N5 and live AIuditor acceptance remain
pending.

## Completed: explicit one-shot onboarding heartbeat

Deploy this API before the matching host installer. Read-only
`POST /agent/onboarding/check` now advertises `onboarding_heartbeat_v1`;
its existing no-write behavior is unchanged.

`POST /api/v1/hypermesh/agent/onboarding/heartbeat` accepts the same version,
registration/device IDs and fresh 64-hex nonce plus `uptime_s`, a strict integer
from 0 through 2147483647 (the existing SQL column's range). It uses only the
saved device credential and tenant binding. Human/site tokens cannot substitute.

The route authenticates from fresh SQL and probes strict AIuditor readiness.
A blocked program returns the bound snapshot with `heartbeat_state=blocked`
and no acknowledgment fields or write. After a successful network probe it
opens a new transaction, locks the device, registration and tenant rows, and
rechecks credentials, active tenant, retirement, device ban, identity and class.
The host must remain a paused, non-lab model host with uncertified certification,
no loaded model, pending/accepted intake and no pending owner closure. An incompatible
state returns 409; the route does not clear or normalize it.

Only `last_heartbeat_at` and `last_uptime_s` are updated. A successful response
is sent after commit, includes `heartbeat_state=recorded`,
`heartbeat_recorded_at` and the exact `heartbeat_uptime_s`, and binds the
nonce and identity. Its checked/last-heartbeat/recorded timestamps agree.
Commit failures return a redacted 503. Existing marketplace reads can reload
this committed observation; no write-through cache is mutated before commit.
No jobs, events, model loads, hold changes, certificate or sell-state writes
are performed by this endpoint. Activation/selling/tunnel flags remain false.

A lost response has an unknown outcome. Retry with the same saved registration
and keys and a new nonce: the operation simply records a new observation. There
is no cumulative charge, grant or queued action to duplicate. The timestamp can
temporarily make the host appear recently seen; it does not mean the agent is
running continuously. Uptime is host-reported evidence, not hardware attestation.
WireGuard, direct host-to-AIuditor connectivity, certification execution and
service activation remain pending.

Tests cover exact SQL update fields and lock scope, post-probe revocations,
blocked program/host states, commit failure and retry, bounds/coercions and
nonce/identity-bound acknowledgments. Only Hypermesh product files change, so
Spanopticon CI selects the Hypermesh-family suites.

## Completed: inactive WireGuard onboarding probe

Deploy the plane before the host installer. `onboarding_tunnel_v1` enables
`POST /api/v1/hypermesh/agent/onboarding/tunnel`, using the same device credential,
registration binding and fresh nonce as the readiness check. The plane verifies
AIuditor readiness, then rechecks SQL authority under lock. Only paused,
never-certified model hosts without a loaded workload or hold can allocate.

The endpoint creates or reuses an idle peer with no lease or applied ack. Host
private keys never leave the host. Allocations share the gateway's existing
server key and refuse conflicting legacy keys, duplicate host peers, occupied
lease associations, and exhausted address pools. Onboarding allocations serialize
on the tenant authority row. One gateway per tenant is currently required.
Gateway/agent tunnel reads refresh SQL-backed state across replicas.

The supported overlay remains 10.77.0.0/24 and the gateway probe address
10.77.0.1. Ensure gateway peer synchronization, public UDP 51820 (or the configured
endpoint port), and ICMP echo on that overlay address work. No paid lease or model
server is required. The peer remains idle after the temporary host probe is
removed, ready for subsequent certification/activation; normal device retirement
revokes it. This API does not acknowledge a tunnel, refresh a heartbeat, certify,
activate, or enable selling.

The host's explicit `check-agent --wireguard` records dated local evidence of a
fresh exact-peer handshake and an interface-bound overlay echo only after local
cleanup succeeds. The plane continues to return `tunnel_verified=false`: it does
not trust a host assertion as certification. AIuditor inference, workload
compatibility, continuous service operation, and physical AGX acceptance remain
separate gates.

Onboarding and paid-lease peer allocation share a tenant-scoped PostgreSQL advisory transaction lock. Contention fails promptly and can be retried with the same identity; transaction cleanup releases the lock on failure. This prevents separate replicas from choosing the same available address or independently generating gateway keys.

## Experimental Apple silicon enrollment

The `darwin-arm64-lab` class is a non-public, zero-priced enrollment class for
Apple silicon with measured system memory. Admission requires the explicit test
deployment tier, independently of production runtime security defaults. An
explicit non-test tier denies admission even if the class row was retained.
Completion rechecks Apple M-series/arm64/Metal report consistency and memory
bounds. Reports alone do not establish physical hardware protection or sustained
performance. New identities stay paused and uncertified; certification, selling
and model leases remain unavailable. Never reclassify an existing enrollment by
hostname; same-owner reinstall still requires real browser approval and retirement.

This carries the deployed host-registration changes from transitional Panopticon
commits af15e810, a78a9356 and 6d5f0374. Destination service dependency/container
closure and runtime cutover remain separate Phase C gates. Owner integration
regressions are retained here and must run against a qualified fixture before
claiming standalone service or live MACMINI-1 acceptance.

## Staged User membership lookup

In TEST only, User can post a verified canonical issuer subject, marketplace
tenant ID and fresh request UUID to `/api/v1/hypermesh/internal/user/host-setup`
with a dedicated `PLANE_USER_HOST_SETUP_TOKEN` and matching `X-Tenant-ID`.
The response echoes the tenant and request IDs. Membership is null unless
the person has an active membership in the bound organization, a tenant Host
role through a group and no current user or group ban. A positive result gives
the user and organization IDs for that request only. Fail closed on unavailable
authority. The operator owns account creation and binding.

## TEST marketplace prerequisite

On the TEST Compose deployment, schema startup accepts the fixed active tenant
and primary organization IDs in `PLANE_TEST_MARKETPLACE_FIXTURE`. It creates
missing rows together and rejects conflicting or inactive records. The startup
renter remains separate. An absent fixture leaves the database unchanged by
this step. The operator still completes the verified Host grant, browser
approval and device proof above. No device or certification is seeded.
