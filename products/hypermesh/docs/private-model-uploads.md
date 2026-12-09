# Private model uploads

Private upload requires the complete metadata, bounded broker, scanner, inspection,
admission, delivery and operations stack. All feature flags default off. The
foundational MS-01 slice alone deliberately returns 503 for browser grants; direct
Azure write SAS is disabled. See [bounded ingress](private-model-bounded-upload.md),
and [lifecycle operations](private-model-operations.md).

Every owner operation uses a verified frontend tenant-session JWT and rechecks
active tenant, bound subject, renter membership and user/authorizing-group bans.
Another renter in the same tenant cannot read or mutate the revision. Responses
are `no-store`; names never determine storage paths.

Paths below `/api/v1/hypermesh/private-models`:

- `POST /`: create a revision using request ID, name, license and the complete
  file manifest (name, exact bytes and lowercase SHA-256). Same-ID retries return
  the same revision; changed declarations return 409.
- `GET /`: list the owner's recent revisions with an aware `before` cursor.
  `GET /{revision}` reads one revision.
- `POST /{revision}/upload-grants`: with the broker integration and fresh physical
  inventory, return expiring per-file broker tokens and fixed block size. The
  portal stages deterministic blocks and commits once; no Azure write SAS leaves
  the broker. See its runbook for exact origin, identity and purpose key settings.
- `POST /{revision}/complete`: bound property reads, require committed versioned
  BlockBlob sizes and seal exact version IDs/ETags. Replay survives restart.
- `POST /{revision}/abort`: stop unsealed grant renewal. Its bytes remain reserved
  until physical cleanup; abort cannot recycle quota around stored bytes.

A session lasts 24 hours; broker grants last at most 15 minutes and every request
reauthorizes current owner, manifest and inventory. Completion is not antivirus,
inspection, runtime admission or public catalog certification. Expected hashes
become trusted only after the isolated worker streams sealed bytes.

The configured whole-revision ceiling is at most 50,000,000,000 bytes. Larger
models remain v1+. Tenant quota defaults to 200 GB; owner quota defaults to one
maximum revision. Concurrent session limits default to five per tenant and two
per owner. Retained record limits default to 1,000 per tenant and 100 per owner;
the tenant limit cannot exceed the bounded retention inventory.
`HYPERMESH_MODEL_OWNER_ENTRY_LIMIT` reserves two physical entries per file (data
and mutex), defaults to at most 1,000 and cannot exceed one quarter of the account
version budget. All retained history counts, including aborted/deleted revisions,
so a renter cannot recycle small files/markers to exhaust the shared entry budget. Preserve request
identity and evidence in retained history. Byte reservations include expired,
aborted, revoked and deleting rows until physical deletion is complete.

Apply the owning migrations and install each dedicated managed identity before
configuration. The API metadata reader cannot write/delegate, the broker cannot
delete/delegate, the scanner/inspection worker cannot publish releases, and the
read signer grants only a currently authorized exact job/version. Worker inventory
includes staged and recoverable bytes; stale or incomplete observations close
writes. No Azure resources were applied by these PRs.

Focused and PostgreSQL tests cover bounded manifests, disabled legacy write SAS,
concurrency/retries, owner/tenant boundaries, durable bans, expiry, sealing and
replacement. Broker tests add malicious bodies, fixed-block replay and create-once
commit. Live interrupted browser upload, distributed leases, Defender delivery,
worker isolation and storage cost/abuse acceptance are deployment gates.
