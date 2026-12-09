# Bounded upload broker

Private browser upload no longer receives an Azure create/write SAS. Azure SAS
cannot impose a byte or version-count cap, so declared quotas alone could not
prevent oversized writes or repeated versions. The replacement is an isolated
upload broker with a purpose-bound 15-minute token for one owned revision/file.
The control plane handles metadata and completion; weights cross the broker into
private Blob Storage. No uploaded code runs in either service.

The broker streams at most one fixed 8 MiB block into memory, checks exact block
index and expected length against a freshly authorized server manifest, and stages
only deterministic block IDs. Retries replace the same block. An Azure lease on a
zero-byte server-owned mutex marker serializes staging and commit across instances.
Each file is committed once with If-None-Match; later retries observe the same
committed file and cannot create versions or additional staged bytes. The entire
revision remains at most 50 GB. Integrity and scan evidence still gate admission.

Quota reservations remain until physical cleanup, including expired/aborted,
revoked and deleting rows. Abort cannot recycle byte quota. The janitor accounts
for staged block sizes as well as committed and recovery versions; unrecognized
inventory closes grants. The previous direct-SAS issue is superseded by this
bounded write path, but requires live adversarial acceptance before enablement.

Run the separate broker ASGI factory with at most 16 admitted requests (two per
owner and four per tenant) and an explicit server
connection limit, a dedicated broker managed identity, the exact storage account,
HTTPS authorization URL and exact HTTPS CORS origins. The plane and broker share
`HYPERMESH_MODEL_UPLOAD_BROKER_KEY`, distinct from scan, inspection and operations
credentials. The plane sets `HYPERMESH_MODEL_UPLOAD_BROKER_URL` to its HTTPS origin;
no configured broker means no browser write grants. Disable HTTP credential/payload
logging. The broker has quarantine read/write/lease permissions and no delete,
scan tag, release-container or delegation permissions. The API's completion reader
has quarantine read only. Scanner, read signer and cleanup identities stay separate.

This PR applies no Azure resources. Verify bounded writes, distributed lease expiry,
interrupted resume, commit response loss, bans after token issuance and real Defender
scan delivery before customer enablement. Allow old write SAS to expire and account
for/remove old unexpected versions before switching the upload lane on.

Slow body reads do not occupy storage slots. Up to four storage operations run
concurrently, at most one per tenant, with a one-second capacity wait and retryable
429/503 rejection. Permission is refreshed after body receipt and capacity wait.
Bodies remain bounded to 8 MiB each with a 30-second deadline: reserve memory for
16 buffers (128 MiB), up to four staging copies, and HTTP/SDK overhead per process.
Use the deployment connection limit and replica budget alongside these bounds.
