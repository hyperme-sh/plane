# Room webhook persistence

Plane owns subscriptions and the inbox for the
[Spanopticon Events handoff](https://github.com/hyperme-sh/controlplane-events/issues/121).
See the [shared delivery model](https://github.com/hyperme-sh/docs/blob/main/architecture/delivery-shapes.md).
Migration 0065 is additive. No legacy site state is imported.

## Caller and scope

Only Events may POST JSON over private HTTPS to
`/api/v1/hypermesh/internal/room-webhooks/`. Give Events and Plane a dedicated
`PLANE_ROOM_EVENTS_TOKEN` bearer and configure Plane's
`PLANE_ROOM_EVENTS_TENANT_ID` with the active tenant UUID. Missing or shared
credentials fail closed. No new route is exposed directly to browsers.

Events authenticates the webhook sender before parsing deliveries. It derives
the tenant from trusted routing, resolves the signed-in principal and checks
current room and forum rights through ACL on each operation. Plane trusts
those service decisions and binds them to the stored room and principal.
Do not forward browser credentials, callback secrets, signing keys or arbitrary
JSON to Plane. Do not log payloads.

## Operations

All requests include `tenant` and `room`. IDs for rooms, messages, objects and
events use 1–256 visible ASCII characters. Principals use the enrolled SEA
principal, independent of a rotated signing key.

| POST | Additional fields | Response |
| --- | --- | --- |
| `subscribe` | owner, recipient | subscription UUID, stable for the same tuple |
| `list` | owner | subscriptions with subscription UUID and recipient |
| `remove` | owner, subscription | ok, idempotent, cascades to the inbox |
| `receive` | subscription, recipient, eventId, event | accepted, identical retries deduplicate |
| `inbox` | subscription, recipient, optional after | events in increasing position order, up to 32 |

Events have a type and author. A `room.message.created` event includes
`message`, `createdAt` and up to 4096 characters of text. An object event
(`room.object.created` or `room.object.updated`) includes `object`, `changedAt`
and kind `task` or `issue`. Times are nonnegative integer milliseconds.
Use the last inbox position as the next exclusive cursor.

## Limits and failures

Plane serializes quota checks and removals on the active tenant row.
Subscriptions are limited to 8 per owner and 128 per tenant. The tenant
inbox holds at most 4096 events. The read and duplicate window is 24 hours.
Expired rows are pruned on the next successful operation, so idle tenants can
retain expired rows on disk. Events must reject stale deliveries before
forwarding and bound retries to two for transient failures only.

Malformed requests return 422. Wrong service or tenant returns 403, unknown
recipient bindings return 404, reused event IDs with different contents
return 409 and exhausted capacity returns 429. Unavailable credentials or
database failures return 503. On an ambiguous commit retry the identical
delivery with the same ID.
