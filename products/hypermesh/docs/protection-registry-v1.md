# Protection approval registry and lease policy v1

The registry stores independent program-review decisions. It does not verify
attestation or enable protected placements. The existing checkout rejection and
empty qualified host lists remain until live enforcement is complete.

## Review authority

AIuditor owns approval policy and independent evidence review. The dedicated
internal API requires `X-Protection-Review-Token`, configured by
`HYPERMESH_PROTECTION_REVIEW_TOKEN` (at least 32 characters). The server records
`HYPERMESH_PROTECTION_REVIEWER_ID`, a UUID identifying that program-review
principal. Neither identity nor credentials come from the request body. Allocate
a dedicated credential to the independent reviewer service; do not reuse an
agent, renter or generic internal token. Keep it in the deployment secret store.
An unconfigured authority returns 503; other credentials return 401. Provisioning
this credential and the AIuditor review workflow remain deployment/integration work.

Endpoints under `/api/v1/hypermesh/internal/protection`:

- `POST /approvals`: tenant_id, device_id, mode, binding, evidence_sha256,
  observed_at, expires_at. Returns approval_id and placement_enabled=false.
- `POST /lookup`: tenant_id, device_id and exact binding. Returns approved_modes
  and placement_enabled=false. This is registry lookup, not lease authorization.
- `POST /approvals/{approval_id}/revoke`: tenant_id and a bounded reason.
  Revocation is tenant-scoped and idempotent; the first identity/time/reason persist.

Binding fields match host evidence: boot_id, hardware, firmware, model_sha256,
runtime_sha256, backend (`cpu`, `uma`, `discrete_gpu`) and context_tokens.
Approve only after independent verification of the content-addressed dossier and
all covered memory domains. Store the earliest observation as observed_at and
cap expiry to that observation plus 24 hours; approval cannot renew old evidence.
The endpoint validates shape and timestamps, but does not fetch or authenticate
artifact contents. Review authority is responsible for their truth and scope.

The device must be active and belong to the tenant. Lookup reads current committed
records, checks exact binding, expiry and revocation, and excludes archived devices.
Each mode has its own decision: one tier never grants another. Requalification
creates a new record rather than modifying the old evidence/reviewer/binding.

## Durable contract

Owner migration `hypermesh_0064_protection`, following
`hypermesh_0064_offer_request`, adds tenant-isolated
`hypermesh_protection_approvals`, its device/expiry index, and lease columns
`protection_policy_version=1` and `protection_requirements=[]`.
Existing leases default to standard execution. Unknown modes, duplicates and
unsupported policy versions are rejected. PostgreSQL prevents changes to lease
requirements after insertion, approval details after review, or a completed
revocation. This also prevents stale replica writes from clearing requirements.

Requirements survive serialization and process reloads. Recovered protected rows
are refused at payment readiness, start enqueue and activation while the live
verifier is unavailable. Ordinary leases keep their existing lifecycle. No
approval record alone populates `qualified_protection_modes` or opens checkout.

## Remaining production work

Implement independently trusted current-boot evidence, attestation/key release
for confidential guests, approval references bound to exact leases, and checks at
settlement, delivery, queued-job polling, host download/load and activation. Add
revocation propagation to active workloads and their existing failure/refund
lifecycle. Connect AIuditor review policy and credential management. Only then
may qualified host listings and protected checkout be enabled.

Tests cover PostgreSQL owner-chain migration, tenant RLS as a non-superuser,
exact binding/expiry lookup, permanent revocation, immutable policy, persistence,
review credential isolation and recovered-lease refusal.
