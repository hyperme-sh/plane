# Storage relay reservations

For [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
Plane owns the stream policy and session ledger installed by migration 0058.
Storage authenticates the caller, checks current room authority before reservation
and admission and on every watchdog tick, and controls the native relay.
The ledger never grants room membership. No bearer for a media session crosses
this boundary. Storage sends only its lowercase SHA-256 digest.

Private HTTPS POST operations under `/api/v1/hypermesh/internal/storage/streams`
require a dedicated `PLANE_STORAGE_STREAM_TOKEN` bearer. One canonical
`X-Tenant-ID` must match the body UUID `tenant_id` and the configured
`PLANE_STORAGE_STREAM_TENANT_ID`. Keep both settings absent until a scoped
relay and policy are provisioned. No public listener is enabled here.

## Controller ownership

Migration 0068 adds a nullable controller ID and expiry to the tenant policy.
Before enabling this contract, stop the old direct PostgreSQL controller.
Its advisory lock cannot coordinate with the HTTP lease.

POST `/acquire` with `tenant_id` and the enabled policy's `generation`.
The response binds both IDs to a fresh `controller_id` UUID. Include that
UUID in every subsequent request, including close. Plane checks ownership
under the tenant lock using the database clock. A competing acquisition or
a stale controller receives 409. A successful `/outstanding` poll renews
ownership for five seconds. No other call renews it. A lost acquisition
response requires waiting for expiry.

When the tenant or policy is disabled, POST `/acquire-cleanup` with only
`tenant_id` after any existing lease expires. Plane returns the tenant,
a fresh controller ID and open sessions. This five-second lease allows
only close, even if admission resumes. It cannot renew or replace a live lease.

The five-second lease covers the existing 1.1-second restart delay and
controller startup. The independent one-second media watchdog remains
mandatory. Stop on a failed poll. A successor must wait out the predecessor's
watchdog and close stale rows before accepting new sessions.

## Ledger operations

All ledger operations except close require the enabled policy's `generation` UUID.
They lock the tenant, check the daily limit of 32 billion bytes and commit
before responding. Each successful response has Cache-Control no-store.

- `/reserve` accepts `reservation_id`, `room`, `principal`, `source_ip`,
  `action` (publish or read), `token_hash` and `expires_at` in Unix seconds.
  Plane sets the start time, charges 391000 bytes per second and caps the end
  at one hour, UTC midnight and the active publisher's deadline for readers.
- `/lookup` accepts the exact `path` and `token_hash` of a pending reservation.
- `/consume` adds `reservation_id` and `media_session` to lookup. It rechecks
  the publisher for readers and admits a session once within ten seconds.
- `/outstanding` returns `tenant_id` and up to 22 open rows in `sessions`,
  including stale generations so the controller can shut them down.
- `/close` accepts `tenant_id`, `reservation_id` and boolean `pending_only`.
  It echoes the request even for an already closed or absent reservation.
  Cleanup remains available after policy changes and never refunds usage.

Reserve, lookup and consume return a session row with the reservation fields
except the digest, plus generation, tenant, path, issued_at, reserved_bytes,
phase (0 pending, 1 active) and nullable media_session. Reject any failure,
timeout or mismatched response. Never retry an uncertain admission as a grant.
