# Private model lifecycle and operations

Customer uploads stay disabled until private storage, the dedicated workers and
all budget/alert controls have live acceptance evidence. This package implements
revocation, retention, physical inventory gating and manifest-aware cleanup; it
performs no Azure deployment.

Owners can POST a reason to `/private-models/{revision}/revoke` or `/delete`.
The transaction closes the revision and validation scope before it cancels pending
starts, revokes tickets and writes deterministic stop and cache-eviction jobs.
Reconnects replay the durable jobs. Successful stops use the ordinary lease end
and settlement path. Existing signed download URLs can remain valid until their
15-minute expiry; host starts require current grants. Deletion requests retain
metadata and immutable audit, with a default 30-day retention window. The operator
can apply a preservation hold through the separate purpose-bound operations API.

Tenant reconciliation runs with bounded concurrency under one two-minute deadline, so a slow
tenant cannot delay the health report past its expiry.

Run `python -m hypermesh_service.private_models.operations_worker` with its own
managed identity, mounted operations token, exact HTTPS API URL/account and explicit
tenant set. It reconciles current owner/admission/runtime authority, closes lost
scopes, marks missing scans unavailable after 24 hours, inventories versions including
soft-deleted bytes (including deleted blobs that only retain versions) in the container named
by `HYPERMESH_MODEL_QUARANTINE_CONTAINER`, which the worker requires, peeks queue age, and conditionally deletes only server-authorized
exact obsolete versions. Active sessions, retained sealed versions, live leases,
unacknowledged eviction and preservation holds block cleanup. Each deletion uses a
60-second SQL claim, a 30-second worker deadline and version/ETag conditions; new holds
must retry during an active cleanup claim. Unknown inventory or invalid staged block IDs/lengths fails closed. Valid broker
staged bytes count against physical budgets.

Write grants require fresh (five-minute) trusted physical inventory, recent successful
janitor work, healthy queue age and headroom below account byte/version budgets.
`HYPERMESH_MODEL_PHYSICAL_BUDGET_BYTES` defaults to 1 TB; version budget defaults to
10,000. Deleted recovery bytes still count until Azure removes them. No new healthy
report is written after an incomplete inventory or failed reconciliation. Configure
`HYPERMESH_MODEL_OPERATIONS_ENABLED=1` to refresh durable stop/eviction work on agent
pull/results; install the matching host eviction capability first.

The bounded broker supersedes direct browser Azure write SAS. Fixed blocks and
create-once commits cap each file and prevent retry-created versions; aborted/expired
reservations remain until physical cleanup. The five-minute inventory gate and
hourly capacity/cost alerts are observations, not instantaneous account-wide byte
limits. Keep live bounded-write and account abuse/cost response acceptance as
customer-enablement gates. Provision the separate broker, metadata reader,
read signer and cleanup identities from the matching Infra follow-up. Configure
scan-cap/queue/worker-health alert routing and verify real failure delivery.
The isolated inspection network policy and trusted lab
identity provisioning remain deployment prerequisites. Models above 50 GB remain v1+.
