# Certification administration inventory

`GET /api/v1/hypermesh/host-qualification/hosts` supplies the portal's live host
certification page. It requires the existing tenant-session program-operator
permission and returns only enrolled, unarchived devices in that token's tenant.
It never returns device credential hashes, enroll tokens or WireGuard keys.

The response carries observed time, a bounded host page, matching pinned model
recipes and an opaque UUID pagination cursor. Page size is 1–100 (default 50).
Latest benchmark and certification-job selection is scoped by tenant and current
page before ranking by creation time with a UUID tie breaker. Pending work and
nonterminal lease reservations (including suspended ownership) and all unexpired
planned onboarding runs are checked independently of the latest-job row, so an
older pending job, older onboarding plan or a lease without a loaded model cannot appear idle. At most
25 NVIDIA GGUF catalog recipes per class are considered, and only complete pinned
qualification recipes are returned. Catalog configuration remains owner-managed.

Certificate freshness requires green state, matching observed/certified inventory
and an accepted check within the existing 24-hour policy. A failed/suspended check
time is not returned as a successful certificate acceptance. Benchmark approval
is a separate receipt. Future class-band rejection reasons are retained on the job and exposed in
the UI. Historical missing reasons remain unknown instead of being guessed
from old failures.

Reference-measurement readiness applies the existing inactive-host gate, completed
owner-registration binding and configured hardware-class lookup. Suspended
certification, lab-designated devices, non-model hosts and rejected/unknown intake
are explained separately from remote certification-window eligibility. Local
measurement collection is unaffected by these server-managed workflow prerequisites.

This GET creates no work and never changes enrollment, intake, certification,
selling, holds, approvals or leases. The portal invokes the existing measurement
authorization and certification-window APIs for explicit actions, with existing
permissions. Certification-window requests always set `preempt:false`.

This inventory does not ingest local report files. Native Mac evaluation uses
the separate authenticated frozen-plan protocol described below. Unsupported
classes remain visible with a concrete blocker. No
permission grants, release/tag changes or deployment are part of this change.

The separate [native Mac evaluator](native-mac-certification.md) supports explicit
inactive-host certificate plans and authenticated Metal results. It requires its
own reviewed native reference and runtime pins; a local report alone is not a
certificate. Experimental Mac activation and automatic renewal remain separate.

## First sustained reference

An interactive network administrator can designate an idle enrolled model host
through the existing audited lab endpoint even when its legacy certificate has
expired or failed. This bootstrap requires accepted intake, observed software
inventory, and a heartbeat less than three minutes old advertising
`sustained-decode-v2` on a supported hardware class. Existing current-certificate
designation remains compatible with older hosts.

Designation changes only the lab role. Selling preference, scheduling hold,
certificate status and timestamps remain unchanged; active leases and other host
work still refuse the change. The next normal heartbeat automatically queues the
pinned sustained measurement. Successful measurement and reference publication
are required before certification can permit rental. A declared capable lab waits
through sustained-owner outages and retry delays instead of falling back to the
legacy measurement. No operator-provided score or automatic lab-role promotion is
accepted.

The bootstrap also stores a server-owned sustained protocol requirement. Missing
or stale capability heartbeats defer qualification instead of permitting legacy
fallback. Ordinary host snapshots cannot overwrite that requirement, and removing
the lab role does not downgrade it. Legacy result endpoints refuse certification
for a host with this requirement.

Manual legacy certification overrides are refused before creating a scheduling
hold for protocol-bound hosts. Their ordinary asynchronous job producer uses the
sustained scheduler, which defers when capability or workload readiness is absent.

## Automatic declared TEST labs

On TEST deployments only (`HYPERMESH_DEPLOYMENT_TIER=test`), the owner can supply
`HYPERMESH_TEST_LAB_BOOTSTRAP` as a JSON object with `schema_version: 1`, the
configured `network`, and a `hosts` list. Each declaration binds `tenant_id`,
`device_id`, `class_id` and a stable unique `request_id`. Deployment configuration
is the authority; heartbeat fields cannot create a declaration. An absent
configuration performs no designation, and other deployment tiers ignore it.

Normal authenticated heartbeats reconcile the declaration after storing health.
The existing locked owner transaction rechecks hardware class, selling holds
and active work. A host without current certification also needs accepted
intake and fresh sustained capability. It records the
stable request with actor `plane:test-lab-bootstrap:v1`, sets the lab role and
required sustained protocol, and leaves posture and certification unchanged.
The same heartbeat then enters ordinary automatic sustained renewal. Busy hosts
and temporary owner-store failures retry on later heartbeats without a dispatch.
A declaration superseded by an explicit designation change is not resurrected by
replaying its request ID. Removing a declaration does not silently revoke an
existing lab role; use the existing audited owner operation when revocation is
intended.

## Host update grace period

Plane compares the build number from Host health with the published pointer for
that build's TEST or production channel. `HYPERMESH_HOST_UPDATE_GRACE_S`
defaults to 86400 seconds from the pointer's publication timestamp. Once the
window expires, a lower reported build is excluded from new ordinary lease
placement and new starts. Existing active leases continue under their usual
rules. Placement also requires a current certificate for the host's environment.

The organization-scoped fleet health response includes the installed and latest
builds, deadline, and overdue status. The existing build-drift alert tells
leasers to check the updater or repair the installation. An unavailable source
retains the last channel snapshot observed by the process. Missing build or
channel telemetry does not establish an overdue update.

### Shared TEST lab fixtures

The [managed fixture](features/host-setup.md#managed-test-lab-fixture) can follow
a fresh managed device UUID. It is separate from explicit UUID declarations,
which take precedence. The locked transaction checks the shared serial, owner,
class and consumed grant. A prior lab decision wins. Fresh uncertified Jetsons
must support sustained-decode-v2. Apple silicon and Strix hosts need fresh
health, accepted intake and an observed hardware shape before first qualification.
Admission preserves the unadvertised posture. A human pause defers admission.
Shared fleet dispatch also requires the physical capacity authority to reserve
the active benchmark lease. An uncertain stop requires owner reconciliation.
