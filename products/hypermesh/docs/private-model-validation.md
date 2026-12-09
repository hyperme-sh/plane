# Private model lab validation and delivery

This slice connects clean, inspected GGUF revisions to the private AIuditor
admission contract and the host's quarantined `path_b` runtime. It enables no
renter placement, catalog publication or certification. All features remain
disabled until explicitly configured and accepted on live infrastructure.

## Owner journey

An active tenant-session renter can read `GET /api/v1/hypermesh/private-models/runtime-profiles`,
then submit `POST .../{revision_id}/validations` with `request_id` and `profile_id`.
The browser selects a deployment-reviewed profile; it cannot provide images, flags,
backend, class, source URL or inspection claims. Profiles pin a Jetson class,
NVIDIA backend, OCI image digest, allowed architectures and bounded context/Jinja/
timeout configuration. Configure the bounded JSON list in
`HYPERMESH_MODEL_RUNTIME_PROFILES`; no default runtime or moving tag is assumed.

Hypermesh builds the complete admission target from current clean scan evidence,
sealed versions and measured inspection. Unknown/incompatible architectures,
missing tokenizer/header requirements and context above inspection limits are
unavailable. V0 accepts exactly one GGUF. Static support remains a candidate until
that exact class/backend/image/configuration completes lab validation and human
approval. Nothing above 50 GB is eligible.

Assignment requires a ready, enrolled lab model host in the same tenant, accepted
intake, current heartbeat/disk telemetry, no conflicting work and sufficient disk.
The transaction persists its exact host, job and target before the remote create.
An authority outage can be retried without choosing a replacement scope. Owner
request IDs are idempotent and retained validation records are bounded. A restart
recovers planned jobs from SQL. Jobs expire after eight hours.

Configure `HYPERMESH_MODEL_ADMISSION_URL` as the HTTPS internal admission API prefix
and `HYPERMESH_MODEL_ADMISSION_TOKEN` as the distinct AIuditor purpose credential.
No redirects, environment proxy or service error body is exposed. Cross-product
integration is versioned HTTP; Hypermesh imports no AIuditor implementation.
`GET .../{revision_id}/validations` checks current owner membership and reads each
exact scoped authority result. An unavailable authority never means approval.

## Lab delivery and results

`HYPERMESH_MODEL_LAB_ENABLED=1` enables lab assignment and delivery only. The existing
device-authenticated agent job pull returns the private `path_b` payload with an
opaque `hmblob:<revision>` source, reviewed runtime/configuration and measured
hash/size. It contains no SAS. No private artifact is inserted into the catalog.

`POST /api/v1/hypermesh/agent/jobs/{job_id}/model-grant` takes `revision_id` and
reauthenticates the installed device. It rechecks assignment, owner membership,
current scan/inspection, reviewed profile, host readiness, disk and the exact
AIuditor sandboxing scope. A completed, expired, revoked, mismatched or reassigned
job gets no grant. Reads require the configured account and `quarantine` container,
server-generated path, immutable version and sealed ETag. The dedicated delivery
managed identity, selected by `HYPERMESH_MODEL_DELIVERY_CLIENT_ID`, has quarantine
read and user delegation, never upload or deletion authority. Grants are HTTPS,
read-only, version-specific, at most 15 minutes, and never persisted. Already
issued SAS access lasts until expiry.

The host uses its verified cache/download path and existing isolated temporary
NVIDIA runtime. Results require matching job/device/content, explicit soak pass,
positive egress observation and its reason. Missing evidence or failed load records
a failed scope. The trusted report enters AIuditor's human hold; it does not resolve
that hold. Exact evidence retries are idempotent, including recovery after a remote
commit and lost local response. The result path bypasses public catalog stamping,
host certification and class-envelope publication.

## Acceptance and remaining work

Apply `hypermesh_0060_model_validation` after scan/inspection. Keep lab/customer
flags off until storage identity binding, real scan delivery, enforced worker
limits, reviewed image availability and jailed lab execution are verified. The
host counterpart is [Host #134](https://github.com/FyberLabs/hypermesh-host/pull/134).
Focused PostgreSQL tests run with the real tenant SQL middleware and a one-connection
pool, and cover authority outages, retry recovery, immutable target/host grants,
late malware, role/profile removal, expiry, missing evidence and absence of public
catalog/certification writes. They mock the authority and Azure, so they do not
establish live runtime acceptance.

Paid selected-host renter leases, live revoke/stop/evict and cache cleanup,
manifest-aware janitor, physical-storage budgets/alerts and the portal journey
remain separate roadmap work. This lab flag cannot authorize a renter job.

Private validation requires operator-provisioned lab IDs in deployment-controlled
`HYPERMESH_MODEL_TRUSTED_LABS`, a JSON mapping of tenant UUID to device UUID list
(maximum 64 tenants and 64 devices per tenant). Empty disables all assignments.
Registering a host with `lab=true` or reporting green telemetry grants no private
model trust. Provision and verify the machine identity before adding its ID; removing
the ID blocks assignment, dispatch, results and read grants immediately.
