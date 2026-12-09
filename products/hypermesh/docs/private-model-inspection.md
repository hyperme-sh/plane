# Private model scan and inspection

This slice adds authenticated malware-result ingestion, durable inspection claims,
and a bounded GGUF static adapter after upload sealing. It grants no runtime,
placement, admission, certification or public catalog authority. Uploads remain
opt-in. Live Defender delivery and constrained worker deployment are acceptance
work; this document does not mark MS-02 complete.

## Evidence and transitions

Defender publishes `Microsoft.Security.MalwareScanningResult` to the Entra-only
deployment-owned Event Grid topic.
The topic delivers to a private queue. Only Defender's verified service principal
may send to the topic; the inspection identity can consume but cannot send queue
messages. The ingress worker forwards validated events using a separate purpose
credential. Browser credentials and the inspection-report credential cannot write
scan evidence. See the [provider schema](https://learn.microsoft.com/en-gb/azure/defender-for-cloud/defender-for-storage-configure-malware-scan).

The API verifies the exact configured topic, frozen storage account/container,
server-generated path and sealed ETag. Defender events contain no blob version ID;
the ETag must equal the ETag captured with that immutable version at sealing.
Results arriving before sealing are retained but grant nothing until the matching
version is sealed. Duplicate event IDs are idempotent. Replaced ETags are ignored.
Every sealed file needs a clean result with its expected SHA-256. Missing, errored,
skipped or hash-mismatched results keep the gate closed. The latest scan timestamp
wins over delivery order; any malicious result for that version is permanently
blocking. A later error invalidates previous inspection; a newer clean rescan can
make it claimable again. Evidence is bounded to 512 events per revision. Overflow
persists a sticky `limited` gate, invalidates inspection and requires a new revision;
a discarded malicious event can never leave an earlier clean gate open.

`POST /api/v1/hypermesh/internal/private-models/scan-results` accepts provider
schema events with `X-Model-Scan-Token`. The configured
`HYPERMESH_MODEL_SCAN_TOPIC_ID` must match the topic resource ID.
`HYPERMESH_MODEL_SCAN_TOKEN` and `HYPERMESH_MODEL_INSPECTION_TOKEN` must be separate,
random secrets of at least 32 characters, configured only on the API and their
respective worker. They are service credentials, never tenant/browser inputs.

`POST .../inspection-jobs/claim` takes `tenant_id` and an idempotent `claim_id` with
`X-Model-Inspection-Token`. Row locking allows one worker per revision. Claims last
90 minutes; restarts/expired claims can be reclaimed. The claim contains frozen
version IDs, ETags and expected hashes. `POST .../{revision_id}/inspection-result`
with a `tenant_id` query parameter accepts only the active claim and rechecks clean
scan evidence. Measured files must match the complete sealed manifest exactly.
Late malware or scan failures invalidate both claims and reports. Owner status
reads show `scan_status` and `inspection` independently of upload state.

## Worker and adapter

Apply `hypermesh_0059_model_inspection` after the upload migration. Run
`python -m hypermesh_service.private_models.worker scan` for queue ingress and
`... worker inspection` for static reads, outside the API process. Both modes use
the dedicated inspection managed identity, never the upload identity. Configure
`HYPERMESH_MODEL_WORKER_API_URL` to the HTTPS internal API prefix ending
`/api/v1/hypermesh/internal/private-models/`; only local development loopback may
use HTTP. Redirects and environment proxies are disabled. `AZURE_CLIENT_ID` selects
the inspection identity. Storage account/container must match every claimed job.
`HYPERMESH_MODEL_INSPECTION_TENANTS` is an explicit comma-separated tenant UUID list.
Workers accept their token through the corresponding `_TOKEN_FILE` environment
variable for a mounted secret, or the API-style `_TOKEN` variable.

Queue messages are bounded. Successful deliveries and terminal schema/not-found/
conflict/size rejections are acknowledged so poison messages cannot monopolize the
queue. Authentication failures, server failures and network errors retry through
queue visibility. Logs include message IDs/counts and rejection codes, never payloads,
HTTP credentials or signed URLs. Inspection retries reuse their claim ID within the
process. Storage, binding and deadline failures are durably counted with idempotent
attempt IDs; three failures close that revision as `inspection_retry_limit` so later
revisions can progress. API outages retain the claim for retry, and one tenant
failure does not skip other tenants. A failed revision grants no runtime authority. The worker downloads only the sealed blob version with an ETag
condition, concurrency one and an 80-minute deadline. It streams all bytes through
SHA-256 and checks exact size, retaining at most an 8 MiB header. No model code,
plugins, templates, uploaded scripts or dependencies are executed.

The first adapter accepts one complete GGUF file. Other formats/bundles receive
`gguf_single_file_adapter_required`. Metadata strings, arrays, total parser work,
tensors, ranks and dimensions are bounded. It validates supported quantization
block sizes, tensor bounds, alignment and overlap, required embedded vocabulary,
architecture and context metadata. Unknown tensor layouts, split models or headers
above the parser limit fail closed. Layouts follow the [GGUF specification](https://github.com/ggml-org/ggml/blob/master/docs/gguf.md)
and [GGML block definitions](https://github.com/ggml-org/ggml/blob/master/src/ggml-common.h).
Reports include static interface candidates, context, tensor/parameter/weight counts,
tokenizer, quantization and license metadata. Memory/runtime/hardware support still
requires the reviewed runtime mapping and scoped lab validation in MS-03.

## Deployment acceptance

`deploy/model-workers.compose.yml` supplies unprivileged, read-only containers,
512 MiB/one CPU/64 PID limits, bounded temporary storage, dropped capabilities and
mounted purpose secrets. Use a reviewed image **digest**, never a mutable tag.
The profile requires an external worker network: operators must provision and
verify default-deny egress with exceptions only for the configured API, identity
endpoint and private storage/queue endpoints. Compose alone does not enforce that
network policy. No host cache, Docker socket or model runtime is mounted.

Before customer enablement, verify live producer identity, Event Grid/queue delivery,
clean/malicious/error fixtures, scan cap and queue-age alerts, missing-result
reconciliation, exhausted retries and worker resource/egress limits. The API leaves
missing scans pending indefinitely; it never treats timeout or a provider tag as a
clean scan. Reconciliation and operations remain MS-05 work. Never enable renter
placement on static metadata alone. Artifacts above 50 GB remain v1+.
