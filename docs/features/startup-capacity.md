# TEST startup capacity inventory

The [startup consumer scenario](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
needs separate selected and foreign catalog targets. The
TEST inventory workflow runs
`python -m hypermesh_service.startup_capacity` in the TEST Plane container.
It supplies the TEST deployment tier for this process. Plane checks the
issuer and Compose database identity before opening a read-only connection.

The fleet request contains only the two scenario catalogs.

```json
{"catalogs":["llama-3.1-8b-q4","llama-3.1-8b-q4-nx"]}
```

Plane reports one `TEST capacity fleet CATALOG RESULT` line per model.
It checks every active marketplace Host by device identity until a candidate
qualifies. A candidate takes precedence over a pending tunnel, which takes
precedence over unavailable capacity. No name, owner binding or fleet size
is prescribed. The original fixed request remains readable during rollout.

Plane reads marketplace placement data and reservations in one read-only
snapshot. It evaluates a detached copy using native renter placement.
The latest heartbeat must report a TEST build. The environment and the
specific catalog pair must be certified. Plane uses its renter host chooser,
including scheduling holds and model fit.

A qualifying host with no ready, assigned tunnel yields `tunnel_pending`.
A tunnel may be established later as part of a lease. A `candidate` has
passed these snapshot checks. It can still require a model load, a channel
update or a shared-capacity reservation. This command never contacts a
release source, reserves capacity, allocates a lease, or pulls tickets.
Only the scheduled Gateway checks can verify actual catalog visibility
and foreign isolation.

## Managed lab diagnostics

With the TEST lab fixture enabled, a separate `TEST lab` line for each
hardware class distinguishes undeclared slots, missing or conflicting rows,
pending enrollment grants and registered Hosts. Pending records have a shared
serial before a Host name exists. Only fixed class and status labels leave
Plane. A recorded heartbeat and lab flag do not prove freshness or job polling.
For each startup model, `registered` means the catalog has a benchmark
revision pointer. A reviewed input alone leaves the result at `no_revision`.
These observations never filter fleet candidates or issue enrollment grants.

## Diagnosing missing rows

The five fleet diagnostics cover the marketplace, startup renter, aggregate
Host enrollment and each catalog. An empty marketplace view says nothing
about enrollment elsewhere. A tenant mismatch never widens the query.
Fleet reports omit device identifiers, names and owner details.

## TEST delegation eligibility

Plane keeps Hosts in the TEST marketplace. Only the primary marketplace
organization supplies candidates. The startup renter organization can use
the AGX Llama target and the independent Gateway control organization can
use the NX Llama target. Neither scope includes the inactive isolation tenant.

The fleet inventory reports `TEST delegation renter` and `TEST delegation control`.
An absent or mismatched binding reports `unbound`. An active binding with no
eligible device reports `unavailable`. A `candidate` must pass normal placement,
[device certification and selling](host-setup.md#first-sustained-reference-and-marketplace-placement),
reservation and heartbeat checks in the marketplace. A pending tunnel
permits initial placement because the lease allocates the peer. The delegation
report counts only hosts with a ready tunnel as candidates. Activation
and ticket delivery require a ready, acknowledged peer for this lease on
the primary Gateway. Active contracts lose eligibility if readiness lapses.
When a Host reports health, Plane commits it with the heartbeat before
notifying other services. A concurrent eligibility check sees the previous
pair or the new pair. A heartbeat without health does not update the
stored build report.
The result conveys no authority to use a device. Activation still requires
reservation under lock, a bounded contract and a signed ticket. The historical
startup lease remains ended.

## Delegated TEST contracts

PLANE_TEST_GATEWAY_DELEGATION selects test-marketplace-delegation/v1 in the
TEST Compose database only. The two fixed recipients must have active
non-purchasing membership. Plane reserves the marketplace device under its
ordinary device lock and requires the shared physical reservation before
starting work. Missing physical bindings leave the scope unavailable.

A synthetic zero-cost contract uses the existing funded state (paid) without
a payment record or checkout. Its ID binds the hourly lease to the device.
Retries retain the same scope and UTC hour. A new hour requires new placement
and a new contract. The scheduled sweep only creates free grants during the 06:00 UTC
hour for the 06:11 startup nightly.
The 05:27 nightly and hourly integration runs outside this hour have no
competing free grants. The 06:07 integration run shares the startup hour.
Existing contracts still reconcile at all times. Outside the scheduled hour,
the background sweep checks PostgreSQL for paid, starting or active TEST
delegations before loading placement data. This read and the recipient checks
run off the HTTP event loop so User startup can still reach Plane during
those queries. A failed read aborts the sweep. On-demand qualification still
runs the full placement checks. Paid reservations and
pending stops retain priority even if startup cannot obtain capacity.
The historical startup lease remains unchanged.

The Host must complete the normal start and acknowledge its tunnel. Plane
signs the recipient tenant into the ticket and returns delegated_tenant_id
on that row of the marketplace Gateway pull. The device stays in the
marketplace. Expiry or loss of eligibility uses normal stop and revocation.
Physical release still requires stop confirmation. Rebuilds never import
old tickets or release an uncertain physical reservation.

Each delegated row carries delegated_key_fingerprints for active renter
keys of its recipient organization only. These do not enter the marketplace
key registry. Gateway still validates the presented key and its scope.

### Sustained TEST heartbeat evidence

The unattended TEST observer can run
`python -m hypermesh_service.lab_heartbeat_windows` inside the deployed Plane.
It binds the five declared lab identities in memory and takes two further
read-only snapshots, each just beyond the configured freshness interval
(up to 180 seconds). Each slot must have a current heartbeat accepted after
the preceding observation. A stale baseline can recover. Replacement, loss
of lab membership, clock inconsistencies or a failed read invalidate the run.
No connection stays open between snapshots. Output contains only fixed
statuses and declared aliases. This samples renewal across two windows and
does not establish continuous availability or benchmark certification.

## Per-slot placement

For each declared Jetson slot, Plane emits a separate `TEST placement`
row keyed by fixed hardware class and catalog. Infra maps that class to
the declared alias. A missing, ambiguous, conflicting or unregistered
slot reports only its lab state. A registered lab reports its own assessment,
certificate freshness, sustained reference stage, selling state, hold,
catalog pair, occupancy, tunnel and renter selection reason. A different
Host can still make the fleet a candidate. Unknown renter exclusions become
`other_exclusion` so raw lease diagnostics never leave Plane.

The reference stage describes the latest sustained assignment matching
this device, environment and catalog. A first run can be pending, passed
or failed. A compact renewal indicates a bound reference. `unobserved`
means no matching assignment was seen. It says nothing about registry
approval. The report never queries the reference service or changes a lease.

## Live TEST discovery

The TEST-only loopback check at GET `/api/v1/hypermesh/internal/test/capacity-ready`
uses the running service's capacity pool. The TEST role has a single connection.
CI calls it inside the container without proxy headers. A 204 requires the
TEST session and database, restricted privileges and exactly the five current
declared tenant/device pairs from the scoped discovery function. A 503 means
verification failed or was unavailable. Neither response includes inventory
data. This check does not reserve slots or establish placement eligibility.

### Managed Jetson tunnel status

For each declared Jetson with a valid lab identity the fleet report adds
`TEST peer <hardware> <stage> <lease phase>`. The phase is none, paid,
starting or active. A missing allocation with no lease can be normal
between qualification windows. The stage distinguishes an absent,
revoked, expired or unassigned tunnel from a pending Host peer or Host
acknowledgement, heartbeat or sync failure, stale handshake and readiness.
A ready peer alone does not establish a live lease or Gateway placement.
The report contains no keys, addresses, device IDs or lease IDs.

## On-demand TEST qualification

The Infra TEST workflow can invoke `python -m hypermesh_service.startup_qualification`
inside the running Plane container before minute 50 UTC. The command calls
POST `/api/v1/hypermesh/internal/test/qualify-gateway` on IPv4 loopback
with the internal token. The TEST-only handler uses the running capacity
pool. HTTP 202 confirms a sweep, not lease activation. It requests the same
two grants under the sweep lock, with no caller-selected device or recipient.
Both memberships and shared capacity must be present. An existing offer,
paid lease, live workload or lab reservation prevents competing placement.
Each grant is independent. A busy slot can leave only one grant queued.

The running Plane owner handles physical reservation, tunnel allocation,
activation, ticket delivery and cleanup. A retry in the same hour reuses the
contract identity and cannot extend the hour. Already active commitments
are left alone. The workflow checks both Gateway model lists independently.
A successful sweep alone does not establish visibility or tenant isolation.

The loopback client retries only HTTP 409 and 503 after one and three seconds.
Attempts share a 40-second budget and stop at minute 50 or an hour change.
Transport failures have unknown outcomes and are never replayed. Infra reads
only the exit code. Codes 20–27 indicate the time window, timeout, transport,
authorization, unavailable route, unexpected HTTP response, busy sweep and
service unavailability, respectively.

### TEST maintenance readiness

On the Plane loopback interface, GET `/api/v1/hypermesh/internal/test/maintenance-ready`
requires the same scoped login and five fresh participant pairs as `capacity-ready`.
In that read-only transaction it also checks that the TEST role can execute
`host_capacity.maintenance(uuid,uuid,uuid,text)`. A 204 confirms readiness.
If discovery passes but this check returns 503, verify the maintenance migration
and TEST grant. The probe never calls the function or reserves a slot.
Ordinary placement and the existing discovery probe are unchanged.

The loopback maintenance response includes `X-Test-Maintenance`. Only 204
with `ready` confirms success. On 503, `scope` means scoped discovery failed,
`missing` means the exact signature is absent, `incompatible` indicates an
unexpected owner or function definition, `denied` means the TEST role lacks
execution permission and `unavailable` means the probe could not complete.
No provider diagnostics or identities leave the probe. The owner installer
reconciles execution privileges even when the migration already ran. It
rejects an incompatible function before changing grants.

### Host health during placement and activation

Placement, activation and active lease checks read the marketplace devices,
device health and fleet thresholds together from one repeatable-read snapshot.
Each Host is evaluated after that read, so a heartbeat received while waiting
for the other reservation does not look like a future heartbeat. A missing or
mismatched health record still fails eligibility. Read errors propagate so
the owner can retry without treating unavailable data as loss of eligibility.
The hourly contract deadline, paid-work priority and peer acknowledgement
requirements are unchanged.

Activation and Gateway ticket distribution require a ready tunnel in that
same Host assessment. A starting lease may wait for a tunnel during
reconciliation, but cannot activate or receive a ticket while waiting.

During Plane restarts, a managed Host can report a tunnel sync HTTP 502,
503 or 504 while WireGuard continues handshaking. For an already active
TEST delegation, reconciliation retains the reservation only within the
fleet sync failure window measured from the first persisted error. It
requires a fresh reported handshake, an acknowledged and unexpired peer
for that lease on the primary Gateway, and all ordinary Host, recipient
and capacity checks. The hourly contract still expires on time.

Plane withholds tickets while sync is failing. After recovery the same
lease can serve again. A stale handshake, lost reservation, revoked peer
or expired recovery window triggers normal failure and stop handling.

### Diagnosing loopback readiness delays

Both local checks use a single dedicated worker and the existing capacity pool.
While the event loop is responsive, a check returns 503 after 15 seconds, before
the 30-second guest HTTP deadline. The worker keeps its slot until the actual
read finishes. Concurrent requests receive 503 and no late result is reused.
On these failures, the loopback-only `X-Test-Probe` header reports `busy`,
`dispatch`, or a `timeout-` or `failed-` prefix with `inventory`, `checkout`
or `transaction`. Inventory includes heartbeat sampling. Checkout includes
connection validation. Transaction includes scoped participant discovery.
An HTTP timeout without a response still requires checking the guest process
and Plane event loop. A timeout does not establish a missing migration.

### TEST recovery occupancy

For each declared, enrolled Halo or Mac mini lab slot, the fleet report emits
`TEST maintenance <hardware> <reason>` for each local condition that would
block maintenance. The read-only inventory checks the same host posture,
selling holds, reboot flag, suspension, live leases and pending jobs as the
controller. It prints no device, lease or job identifiers.

`no_local_blocker` describes the snapshot only. The controller still has to
reserve the physical slot. Another participant can hold that slot even when
all local checks pass. Never release a reservation based on this report.
