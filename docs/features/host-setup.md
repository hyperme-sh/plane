# Existing TEST Host membership

[Startup architecture](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
describes the operator and renter boundary. [Host registration](../../products/hypermesh/docs/host-registration.md)
covers device approval.

Staged User sends POST `/api/v1/hypermesh/internal/user/host-setup` over the
private service network with a dedicated `PLANE_USER_HOST_SETUP_TOKEN`
bearer and one `X-Tenant-ID` matching the marketplace tenant. The JSON body
has exactly `tenant_id`, a fresh nonzero `request_id` UUID and the verified
issuer `subject` as a canonical nonzero UUID string. Only the TEST tier and
TEST issuer support this lookup.

A 200 response carries `Cache-Control: no-store`, the tenant and request IDs
and `membership`. Membership contains `user_id` and `organization_id` only
when the tenant and user are active, the user is undeleted, the operator
binding matches an active organization membership, the user belongs to the
Host group and no current user, subject or group ban applies. Otherwise it
is null. The query uses one tenant-scoped read-only snapshot.

Reject missing or mismatched credentials and tenant scope, malformed input,
database errors and mismatched replies. User checks again at session issuance.
The lookup never provisions accounts, bindings, roles or devices.

## Recovery after maintenance or failed activation

A registered Host with current Host certification may probe its existing idle WireGuard peer
while draining after maintenance or reporting selling after a failed start.
Plane rechecks identity, class, holds and loaded work under the allocation lock.
Recovery cannot allocate a new peer, reuse a leased peer, authorize selling,
refresh liveness or change the reported posture.

## TEST marketplace reconciliation

With the fixed TEST marketplace and PLANE_TEST_HOST_OWNER from Infra, schema
startup creates the missing local leaser record and reconciles Host membership
and the primary binding in one serializable transaction. An existing matching
subject and email keep their local ID. Incomplete membership on an established
binding requires operator review. The interactive command remains separate.
Plane never creates issuer credentials, approves devices, changes pauses or
selling, or copies certification. All five shared aliases require real enrollment.

## Operator assignment in TEST

Only an authorized operator with an interactive terminal in the TEST Plane
container can run `/app/.venv/bin/python -m hypermesh_service.host_setup_operator`. The command
takes no arguments. Review the designated `host-owner` and `primary` entries in
the TEST fixture declaration and type `assign TEST host-owner to primary` at
the prompt to confirm. Piped input is refused. Keep this command out of
startup, deployment and scheduled workflows.

At TEST startup, Plane prepares the declared marketplace tenant and its
`hyperme.sh` network together. User checks both through the scoped tenant
lookup. A disabled network or a different tenant assignment stops startup
without changing that state.

The command requires the TEST tier, issuer and Compose database, the exact
`PLANE_TEST_MARKETPLACE_FIXTURE` pair and an active marketplace with the
declared primary organization. The existing user's issuer subject and email
must both match. An absent, ambiguous, inactive, deleted, closing, retired
or banned identity stops the transaction. Bans on existing groups and the
proposed Host group also stop it. Resolve conflicts through the owning
authority before retrying. The command never creates or reactivates accounts.

One serializable transaction adds missing Host membership and the primary
organization binding. A missing Host group gets a tenant-local role with
empty permissions. An existing Host group must have a tenant-local role with
empty permissions. A new primary membership has member access without
purchase rights. Existing active member purchase settings stay unchanged.
The command rejects revoked memberships, other organization roles for that
membership and conflicting bindings. Repeating a successful assignment
leaves existing rows unchanged.

Exit zero confirms the assignment. Device approval, enrollment, heartbeat,
certification and capacity checks remain separate.

## TEST registration authority

The fixed TEST leaser uses the marketplace fixture in the Compose database.
Plane checks that tenants and users resolve inside plane_owner before reading
active membership. Missing tables block enrollment. Other subjects and
production keep their existing identity authority.

For the designated Host in the primary organization, registration asks
staged User for a current ban decision at
`POST /api/v1/internal/host-authority/bans`. The TEST Compose transport
uses HOST_IDENTITY_OWNER_TOKEN. User queries Plane's active-ban predicate
with PLANE_USER_BANS_TOKEN. Missing authority or an invalid reply blocks
registration. The existing HTTPS transport remains separate.

The nightly runs `hypermesh_service.host_registration_probe` in a read-only
transaction. Only the fixed success marker confirms the registration owner
check. It never submits a registration or approves a device.

### Benchmark failures and retirement

Host can submit a failed certification job with an `unbenchable_reason` code
such as `runtime_rejected`. The latest completed benchmark determines the
operator's `unbenchable` indicator. A successful retry clears it. This count
overlaps online selling posture counts. Only an owner-requested pause job
can introduce a pause. Retirement sets the device off. Catalog reads return
503 with detail `catalog not benchable` while no public class has a pinned
benchmark candidate.
### Fleet benchmark revisions

The network admin registers an immutable revision through fleet admin models.
A publication candidate uses a distinct model ID per class, with an approval
specifying task, minimum sustained duration and rate, runner version and
runtime SHA-256. The AGX bench alias maps to agx-large. The AGX batch
drafts stay unpublished until an immutable source and approval exist.
Compiled revisions include the target, compiler and runtime versions and
per-file hashes. The agent receives these pins in benchmark and reports
measurement on the authenticated scorecard before completing the job.
Only the current lab assignment may publish its matching revision. Model
changes require a new revision. Exploratory fleet samples do not publish.

The network administrator pins an independent verifier's public
key in `approval.verifier_public_key` as lowercase hex. The private key stays
outside Host. After validating the runtime and measurements the verifier
signs the canonical `signed_measurement` payload in `benchmark_matrix.py`.
Host relays the hex signature in `measurement.signature`. Plane verifies it
against the assigned revision, job, software environment, hardware class,
device, tenant, runtime, sample duration and measured values. Only the
latest network-admin lab designation, active since assignment, authorizes
publication. An enrollment lab flag alone carries no publication authority.
Container measurements include the observed runtime hash. Metal reports the executable and collector from
the current native policy. Chat measures tokens per second, speech measures
audio seconds per second, vision measures frames per second and embeddings
measure vectors per second. The public catalog retains its public SKU filter.
A measured revision does not change pricing or enable a private SKU.

### Automatic TEST lab scorecards

For a declared managed TEST lab, the successful automatic benchmark transaction
also saves the device and catalog scorecard when it publishes the current
approved revision. Receipt of an agent sample alone cannot publish a pair.
A newer scorecard wins, and the pair reader rejects a fleet scorecard for a
superseded revision. This does not renew the device certificate, change selling
or supply a reservation. Placement still requires a current device certificate,
matching environment, class and sustained measurement.

### Sustained Host certification

Catalog benchmarks measure a model on a hardware class. Host certification
checks one enrolled device in its current software environment. Each Jetson
class needs its own initial measurement if it lacks a sustained reference.

For an unmanaged Host reporting a hardware signature, Plane requires a
matching intake signature and registry approval before establishing that
reference. Managed TEST enrollment applies only to the declared device.
A fresh heartbeat from an idle Host that supports the measurement protocol
can trigger a sustained run. Queuing the run leaves the selling choice
unchanged. The Host still needs to pass.

Read results at `/devices/{id}/certification/runs`. Existing clients can
continue reading `path_b_state` and `last_path_b_at`.

### Automatic fleet dispatch

When registering an approved immutable revision the network admin may set
automatic_bundle to one of its declared bundles. This authorizes that revision
for current and future designated labs of its class. Omitting the field retains
explicit targeting. Registration retries preserve the same plan, even after
cancellation. No draft, enrollment flag or new host can grant authority.

Normal agent polls reconcile targets under the device lock. Current successful
samples are reused until a new approval, lab grant, hardware or software change.
Failed assignments retry after an hour. Busy or blocked devices are rechecked
after five minutes. GET /api/v1/hypermesh/fleet/admin/automatic/{class_id}
lists active request IDs. Inspect admin/actions/{request_id} for per-device
reasons or PUT admin/actions/{request_id}/cancel to stop future assignment.

### Oracles assignment lookup

Oracles privately posts tenant_id, device_id, job_id, network and environment
(test or production) as JSON to /api/v1/hypermesh/fleet/verifier/assignment.
Configure a dedicated per-environment PLANE_ORACLES_ASSIGNMENT_TOKEN (32 random
bytes encoded as lowercase hex, sent as Bearer), PLANE_ORACLES_ASSIGNMENT_TENANT
and PLANE_ORACLES_ASSIGNMENT_ENVIRONMENT. Use the configured network. No fallback
to agent, admin or settlement credentials. This credential conveys no signing power.

The response supplies the canonical job identifiers, environment_hash, class_id,
catalog_id, suite_id, runtime, image_ref, revision_id, file_hash, artifact,
backend, approval, purpose and expires_at. Compare these with observed evidence
on every signing attempt. Do not cache or sign after expiry. Missing authority,
revocation, supersession, holds or completion invalidate the lookup. Repeating
a pending lookup does not claim a job or mutate it. Plane rechecks publication.

### Verifier algorithm and environment

Read GET /api/v1/oracles/fleet/keys on the matching environment. Pin the
returned algorithm and verifier_public_key in the immutable approval. ES384
uses P-384 uncompressed SEC1 points (04 and two 48-byte coordinates) and
96-byte raw R || S signatures. Ed25519 uses 32-byte raw keys and 64-byte
signatures. All encodings are lowercase hex. Legacy approvals without an
algorithm retain Ed25519. Host relays measurement.signature unchanged. The
approval selects the algorithm, and any optional measurement tag must agree.
An absent measurement tag preserves the original canonical v1 bytes.

Configure PLANE_FLEET_ES384_PUBLIC_KEY and PLANE_FLEET_ED25519_PUBLIC_KEY
from the same environment. Never copy TEST pins into production. Only Oracles
holds private keys. Leave approvals and publication pending until the verifier
is live. Oracles sends the SHA-256 hex digest of the Host machine bearer in
machine_digest with the private lookup. Only a response with machine_verified
true confirms current machine authority for that assignment.

### Rebuilding TEST benchmark plans

Plane uses the immutable model records written by a current human network
administrator at PUT /api/v1/hypermesh/fleet/admin/models. These supply the
approved artifact, class, runtime, verifier key and explicit automatic_bundle.
At TEST startup Plane reconciles the marketplace records even before hosts
poll. An identical authorized registration also repairs missing derived work.
A cancelled benchmark remains cancelled. A newer catalog pointer supersedes
the old plan, which becomes ineligible for dispatch and publication.

GET /api/v1/hypermesh/fleet/admin/automatic/{class_id} reports per-model gaps
independently of host availability. The TEST administrator
fixture replays reviewed inputs after a rebuild. Catalog entries alone convey
no approval. See the [shared fleet contract](https://github.com/hyperme-sh/docs/pull/23).

### Initial TEST benchmark registration after a rebuild (Plane #136)

Infra supplies PLANE_TEST_BENCHMARK_ADMIN from the enabled network-admin
fixture. During TEST startup Plane checks the Compose database, issuer,
assignment scope, managed aliases and marketplace before using the same
registration service as PUT `/api/v1/hypermesh/fleet/admin/models/test-initial`.
The unattended path never logs in or relaxes the public route's access checks.

1. The five initial drafts describe seed artifacts. Match the reviewed model
   source, hash, size, context, target class and runtime. Supply a reviewed
   approved image for each Vulkan runner and a native policy for Metal.
2. Use a stable revision UUID per model and class, bundles and an explicit
   automatic_bundle. Include the approved algorithm, current verifier_public_key,
   task, runner_version, runtime_sha256, min_sample_ms and min_rate.
3. Each registration transaction checks the catalog pointer and single active
   automatic plan before committing. Existing cancellations and superseding
   revisions block bootstrap. Inspect the per-class missing-review, blocked
   or registered results in CI. Never rotate UUIDs to override a cancellation.
4. GET `/admin/automatic/{class_id}` and match the revision and single plan
   even with no matching host. Following [Host registration](https://github.com/hyperme-sh/host/issues/389),
   record normal polling, completed assignment and verified passing scorecard
   for that revision. Leave #136 open until that evidence exists.

The TEST startup fixture accepts `previous_revision_id` beside each reviewed
Jetson proposal. Plane locks the catalog and checks the named current model
and its active automatic plan. Only the approved runtime hash and revision
UUID may change. A new revision needs its own measurement. Replaying the
current revision keeps its results. An empty database still uses initial
registration. The public initial registration route accepts no predecessor.

| Class | Inputs still requiring review |
|---|---|
| agx-large | llama-3.1-8b-q4, signed NVIDIA build and workload context |
| nx-volume | llama-3.1-8b-q4-nx, NX memory budget and signed NVIDIA build |
| thor | separate model ID and signed NVIDIA runner |
| apple-silicon | Llama 3.1 8B Q4 and reviewed native Metal executable digest |
| amd-ryzen-ai-max-395 and amd-ryzen-ai-max-495 | separate Llama 3.1 8B Q4 IDs and signed Vulkan runtime per class |
| Radxa and Renesas | class-specific CPU runtime or target-specific compiled files, compiler and runtime pins where supported |

All classes still require administrator-selected thresholds, verifier and
bundle policy. Signing or catalog seeding alone cannot authorize dispatch.

### Managed TEST lab fixture

PLANE_TEST_MANAGED_LABS lists the explicitly opted-in shared aliases for the
primary TEST marketplace organization. The deployment must also bind those
aliases in HYPERMESH_MANAGED_FLEET_BINDING. At startup Plane prepares pending
slots for AGX64-1, J4012-1, MACMINI-1, HALO395-1 and HALO495-1 when declared.
An existing serial or same-name registration, including an archived one,
prevents automatic recreation. The fixture creates no credentials or scorecards.

An authorized host owner obtains a fresh grant through the existing device
enroll-token route. Use the [Host handoff](https://github.com/hyperme-sh/host/issues/389)
for a replacement UUID. Reconcile shared physical capacity with the current
device IDs on both Planes before dispatch. A successful heartbeat with accepted
intake can trigger audited admission. The fixture never changes a selling choice
or replays a superseded lab role. A pending slot is not a registered host.

#### First sustained reference and marketplace placement

For the [startup scenario](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md),
Plane can establish a missing sustained class reference from a managed TEST
lab without approving its hardware shape. Both PLANE_TEST_MANAGED_LABS and
the shared fleet binding must match the enrolled, unarchived primary
marketplace slot, including serial, alias and class. The model Host needs
an active lab designation, accepted intake, an observed shape and either
`n/a` or `selling`. An owner closure, reboot requirement or selling hold
blocks this authority. Plane checks eligibility when assigning the first
measurement and again before accepting a successful result. The measured
environment and job pins must still match. No other Host inherits approval.

In every environment Plane treats `n/a` and `selling` alike for placement.
Released installers still receive the original `n/a` during onboarding.
An idle Host can complete onboarding and certification in either state.
A manual certification plan reserves the device against competing leases
and fleet benchmarks until completion or expiry. Lab qualification reserves
the device when its agent claims the plan.
Once certified, it can take a lease without a resume command. Placement
still checks freshness, workload fit, maintenance, holds and reservations.
Paused, draining and off Hosts remain unavailable. The fleet's selling
count includes certified legacy Hosts, so it can overlap the raw `n/a` count.
See [delegated capacity](startup-capacity.md#test-delegation-eligibility).

In every deployment, a heartbeat records a new hardware shape as observed.
Repeated reports preserve the tenant’s existing review decision. To approve
an observed shape, a tenant operator uses
`PUT /hypermesh/host-qualification/shapes/{signature}/approval`.

For each declared class the read-only fleet inventory emits
`TEST shape <class> absent|observed|approved`. Absent means no registry row
matched a unique enrolled slot's current hardware shape. Observed means the
registry has a matching row without approval. Approved describes only that
registry row. It does not establish a current device certificate or prove a
benchmark passed. A compatible existing sustained reference may allow
certification without first establishing a new reference.

PLANE_TEST_REVIEWED_REVISIONS carries a JSON list of at most 20 exact ModelRevision
inputs. Supply only administrator-reviewed public inputs without session headers.
The initial TEST admin GET returns these under reviewed_revisions after validation
against the enrolled pins. An empty list retains all five drafts and creates
no work. GET never activates plans. Reconciliation runs on TEST startup.

### TEST controller

POST `/api/v1/hypermesh/agent/test-lab-controller` with marketplace
`X-Tenant-ID` and JSON fields `alias`, `issued` (Unix seconds), optional
`device_id` and `signature`. Sign UTF-8
`plane-lab-v1/{tenant}/{primary_org}/{alias}/{action}/{issued}`
with the dedicated key (Ed25519, ECDSA/SHA-384 with a 384-bit or larger
curve, or ML-DSA-44/65/87 with empty context). The configured
`PLANE_TEST_LAB_CONTROLLER_SPKI` is the Base64 DER public key and determines
verification for both endpoints. Use standard Base64 for the signature
(up to 6172 characters). Deploy verifier support before coordinating a key
change with the [controller](https://github.com/FyberLabs/host-health/issues/40).
The existing key remains in use until that change.
The action is `observe` without a device or `grant/{device_id}` with the
current pending UUID. Requests expire in 60 seconds. Each grant advances
a per-device timestamp under row lock. An observation returns only id,
host_name, enrolled, lab and last_heartbeat_at. Grant returns enroll_token
and synthetic_terms_version. Use the native scoped enrollment API.

Only the declared TEST marketplace and primary organization use the
configured public key. The deployment records a versioned synthetic
Terms fixture on pending slots. This represents the disposable account
only. It supplies no human consent, certification, selling choice or
general organization session. Existing human and service APIs are unchanged.

For a controller grant, Host includes the returned `synthetic_terms_version`
in scoped enrollment. Plane matches the stored grant hash, version and
device and limits first use to five minutes. The existing exact credential
retry remains available if a successful response was lost.

Only the synthetic variant returns 200 with the matching
`synthetic_terms_version`. Host must verify that receipt before recording
synthetic enrollment. Standard managed enrollment still returns 204.

The controller resolves the declared owner through the same membership,
group and staged User ban decision as registration. Grant issuance and
synthetic enrollment additionally require the staged User
`/api/v1/internal/host-authority/lab-bans` decision for that exact subject
and one device. Missing authority blocks enrollment.

## Shared capacity participants

The [startup architecture](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
links the Host assignment flow to this contract. Plane's [participant installer](../../deployment/shared-host-capacity.md)
uses the migration login to reconcile the complete TEST inventory in one
transaction. Each declared physical alias has one stable slot shared across
environments. One enrolled TEST host suffices. Production entries are optional
and previously installed production assignments survive their omission.

After a TEST rebuild a new device UUID can replace the previous one on an
idle slot. Omitting a TEST participant removes its idle binding. An existing
UUID keeps its original slot and owner even across inventory gaps. A lease or certification still holding a
changed slot prevents reconciliation until release. Replay leaves unrelated
reservations intact. Both runtime logins can reserve, check ownership, list
pending work and release leases through functions. Only TEST can invoke
the corresponding certification functions. Neither runtime writes the
participant or reservation tables directly.

Once enrolled, an exact shared TEST slot uses the same fixed marketplace
owner for the machine identity check as for signed registration. Plane
checks current membership and the primary organization in the request
transaction and consults User for owner and device bans. The device still
authenticates with its own credential. A registration receipt alone does
not count as a heartbeat.

### Runtime discovery

With the [login-scoped device source](../../deployment/shared-host-capacity.md#login-scoped-device-discovery)
Plane reads participants before serving and before each lease sweep.
Until the first successful read, participant checks return 503 and the
sweep defers lease changes. Successful reads replace the snapshot, including an empty
result. A failed read preserves the last snapshot and retries on the next
sweep. Shared devices without a binding remain unavailable. The reservation
functions still check the current database mapping for each request.

The Plane migration login initializes missing capacity schema steps in the
same transaction as participant reconciliation. An initial install, a retry
after partial provisioning and a TEST inventory replacement use the same
[owner installer](../../deployment/shared-host-capacity.md). The serving
logins retain function access only.

The TEST inventory reports heartbeat freshness for each declared hardware
class separately from lab admission. A current heartbeat falls within the
tenant fleet health window and is no later than the observation time.
Missing, stale, future and unavailable readings cannot confirm freshness.
The report omits device identifiers and timestamps.

### Ban checks during concurrent Host requests

Plane waits for User while processing Host requests. User calls back to
`POST /api/v1/hypermesh/internal/user/active-ban` before answering. If all
ordinary HTTP database permits belong to those waiting requests, the
callback must still be able to finish. Plane admits one such read at a time
per middleware instance independently of those permits. Plane checks the
service credential and tenant before reserving that slot. The handler uses
the existing primary pool for its own read-only transaction and sets the
tenant there. It needs no outer async database checkout. The database
guard, dedicated service credential, tenant checks and failure responses
still apply. An unavailable ban decision never grants access.

Machine authority discovery uses a separate limit of three concurrent
AIuditor calls per Plane worker. Only GET on the configuration route
uses this path. It keeps tenant validation and the database durability
guard, but needs no SQL transaction while it waits for AIuditor. Enrollment
and credential changes continue through normal database admission.

## TEST agent releases

In the test deployment tier, HYPERMESH_TEST_HOST_ARCHIVE selects a read-only
JSON file containing the Host channel index and the archive publication time.
Plane reads the current file on each request. The existing authenticated
agent endpoint returns HTTPS links under the build-specific GitHub release.
Agents verify the signed checksums, release metadata and executable before
installation. The production channel retains its existing store.

### Shared TEST profile maintenance

The signed lab controller posts to `/api/v1/hypermesh/agent/test-lab-maintenance`
for a declared macmini-1, halo395-1 or halo495-1. Send the same tenant header,
clock and signing algorithm as enrollment. The JSON fields are alias,
device_id, operation (a fresh UUID per recovery), action (acquire or release),
issued and signature. Sign the UTF-8 bytes of
`plane-lab-maintenance-v1/{tenant}/{organization}/{alias}/{device_id}/{operation}/{action}/{issued}`.
The response repeats alias, device_id and operation. Only status `held`
with `drained=true` permits recovery. If new work or a hold appeared
after a lost reply, `held` with `drained=false` confirms ownership so
the controller can release its unused reservation without staging. Retry `occupied` later. A refusal or unavailable authority
never authorizes staging. Release that same operation only after the remote
helper has stopped. The release response is `released`, including on replay.

For an enrolled, matching slot with no recorded heartbeat, the owner can
sign action `first-start` instead of `acquire`, including before lab
designation. This also covers agx64-1 and j4012-1. It reserves the same
physical capacity and preserves all work and hold checks. It neither grants
lab status nor authorizes a build change. Ordinary acquire remains limited
to the three admitted profiles above. Retry a lost response with the same
action and operation. Use `release` with the original operation even if
the heartbeat arrived in the meantime. See
[host-health #16](https://github.com/FyberLabs/host-health/issues/16).

Install the capacity migration before enabling the owner job. An interrupted
owner retains its reservation. Never release based on elapsed time. See
[shared capacity](../../deployment/shared-host-capacity.md) and
[host-health #28](https://github.com/FyberLabs/host-health/issues/28).

## Private hosting

See [owner privacy and self-use](../../products/hypermesh/docs/organization-self-use.md#private-hosting) and [default selling](../../products/hypermesh/docs/sell-pause-v0.md#default-selling-and-private-hosting).

### TEST lab build and selling status

Startup inventory emits an optional `TEST halo-build <class> <version> <commit> <state>`
line per Halo, `TEST jetson-build` per Jetson and `TEST mac-build` for MACMINI-1.
The companion `TEST lab-status` row names the class, certification freshness,
selling state, selling hold and latest automatic fleet job for the current
environment, shape and model revision. A plan alone leaves the job unobserved.
`TEST fleet-card` reports the assignment creation time in UTC and a separate
result for the signed sample stored on the automatic job. `accepted` requires
a passing assignment and a qualifying signature and measurement. Catalog
publication and native certification are separate. `stale` marks mismatched
inputs, `missing` a pass without a sample, and `rejected` an explicit verification
failure. Other cases are `unknown`. Assignment time does not identify a build.
A failed job can include a separate `TEST lab-failure` category. Unknown
reasons appear as `other`. Raw diagnostics stay out of the report.
Lab enrollment and selling do not establish public placement eligibility.
Each record requires unique enrollment with a current heartbeat and TEST health
received in the last two minutes. Compare both versions and commits with the
moving signed TEST release while the state is still uncertified. Missing rows
do not show whether an update happened. This read never reserves capacity
or starts certification.

### Shared Halo reboot recovery in TEST

Automatic native certification for an enrolled, reboot-held shared Halo requires
its matching fleet alias and hardware class, accepted intake, scoped enrollment,
current machine credential, fresh published TEST collector, reviewed per-class Vulkan inputs,
existing reference and exclusive reservation. Missing inputs keep the host held.
A passing measurement updates certification only. The heartbeat reports
`reboot_certification_current` for an environment-matched green result under
24 hours old. Host must still verify the changed boot, OS marker, idle state and
runtime and send explicit readiness on a subsequent heartbeat. This path neither
creates registrations nor authorizes ordinary jobs during recovery.

The machine request uses the device UUID as its signing context and request ID.
Migration 0086 retains the installer foreign key and allows its absence only for
agent-claimed native Halo Vulkan certificates. Each plan, reservation and result
rechecks the machine token, declared slot and lab authority. A selling TEST
Halo with a previous green verdict and changed inventory can renew without
a reboot hold. Renewal requires the published collector, a verified reference
and exclusive capacity. It cannot bootstrap a reference. A fleet benchmark
pass alone cannot update the certified environment. Browser
registration IDs keep the installer path. A device secret cannot authorize this
machine request. Manual operations remain unavailable on that path.

### Update the legacy TEST Halo before certification

The signed controller action `recover-287` requests exclusive maintenance
for HALO395-1 or HALO495-1. The latest tenant and device health row must
report TEST 0.0.287, zero lease containers and a heartbeat within two minutes.
Only the reboot condition may remain. A pause, suspension, selling hold,
live lease, pending job or shared reservation still prevents staging.

Host-health verifies the signed moving TEST release, updates the dedicated
agent and releases the reservation. This operation never changes the reboot
flag, grants a lease or certifies the host. Certification requires the updated
collector and its own exclusive reservation after maintenance. An ordinary
`acquire` continues to respect the reboot condition.

### Maintenance before automatic Halo certification

For shared TEST Halos, Plane checks [shared maintenance](../../deployment/shared-host-capacity.md#test-halo-maintenance-visibility)
before setting `native_certification_due` and again on automatic planning
in case maintenance began after the heartbeat. A held or unknown slot
defers the request. An updated build alone does not clear the reboot
checkpoint or resume selling.

### Measured TEST Halo reference bootstrap

The TEST administrator uses each reviewed physical Halo Vulkan draft to
register a separate native catalog, prefixed with `native-`. It shares only
the approved GGUF metadata. No container score, runtime image or certification
is copied. AIuditor must serve the corresponding class and catalog suite.
A missing review or conflicting catalog blocks registration.

Migration 0088 allows a machine-bound automatic qualification for an empty
suite baseline. A missing verified reference requests a first-reference run.
An unverified reference, mismatched class or stale policy blocks publication.
The current TEST collector measures under exclusive reservation. Plane persists
the measurements before conditional signed publication to AIuditor. Replays use
the original run and timestamp. A second, independent certification run must
pass against that reference before Host can report post-reboot readiness.

### Reserve HALO395-1 for an owner reboot

The signed TEST controller may request `reserve-reboot` for the enrolled
HALO395-1 slot while it reports draining and reboot required. Other holds,
active work and stale or unknown container counts still prevent admission.
This action reserves shared capacity only. It does not reboot a host.

The owner must confirm the OS marker and local idle state, retain the
operation UUID across retries and proceed only on a held, drained reply.
Recheck local occupancy before reboot. Keep the reservation until the same
machine returns with a changed boot, then release the same operation.
If the request returns held but busy, release it without rebooting.
Neither operation clears the selling hold or grants certification.

### TEST job polling during AIuditor replacement

If the local AIuditor connection fails during TEST job authentication,
Plane returns 503 with `Retry-After: 1` before job selection. The Host
can use its existing single retry outside the request transaction. Every
poll requires fresh authentication. Plane does not wait or replay the
lookup. HTTP errors, read failures and selection failures receive no
new retry hint. Fixed warnings distinguish connection failures from
other authentication and selection 503s.
