# Status observations

[Shared architecture](https://github.com/hyperme-sh/docs/blob/main/architecture/README.md#service-status)
· [Worker contract](https://github.com/FyberLabs/infra/blob/main/docs/features/status-worker.md)

The Spanopticon edge exchanges a dedicated product key and tenant header for
a service JWT. Plane verifies its tenant and requires `status:probes:read`
for GET or `status:probes:write` for POST at `/api/v1/hypermesh/status/probes`.
Only the Worker uses both scopes. Neither route is anonymous. The Worker
projects public data separately from the authenticated view containing ERP.

POST accepts a `probes` object keyed by fyberlabs, hypermesh, brewnix, s3rch,
gitlab and erp. Each observation contains a timezone-aware timestamp,
latencyMs, nullable httpStatus, ok, status and errorCategory. Responses and
headers from monitored sites are excluded. The latest observation time sets
the five-minute slot. A newer batch can replace the same slot atomically.
Identical or older retries leave it unchanged.

GET returns a `history` map with those six keys and arrays ordered oldest
first. Only the most recent 288 batches within 24 hours are visible.
Expired rows are removed on the next tenant write. Migration 0061 enables
forced tenant row security. Roll out Plane before the consuming Worker.
