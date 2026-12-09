# Peer inventory and private status

Plane stores tenant-scoped peer declarations and explicit expiring grants in
PostgreSQL. Set `HYPERMESH_PEER_PLANE_FILE` to the owner-rendered `plane.json` to
seed at startup. Without this setting no peer storage or listener is activated.
A configured peer inventory requires the owner database; invalid declarations
refuse startup. The standalone CLI remains file-backed; the optional runtime
listener described below reads current owner inventory.

Seeding inserts missing pins and updates URL/compatibility only. It preserves
state, handshake history, grants and peers omitted from later files. A new pin is
a new peer with no grants; operators must explicitly disable old pins. Recognized
grants are `peer.handshake`, `status.read`, and `lease.request`. Unknown capabilities,
unknown peers and expired grants are refused. No grant is created by startup.
The storage helper is internal; the operator routes below manage explicit grants.

Migration 0023 is additive, tenant-scoped with forced PostgreSQL row security,
and independently recorded in the feature schema ledger. Older builds retain
their schema identity. Digest billing activation, pricing and refunds are unchanged.

Spanopticon renders listener secret references. Plane runs the authenticated
listener and operator inventory. Private status export requires a separate grant. Pending lease requests have their
own grant and do not confer spending authority.

## Runtime and private status

Plane reads `HYPERMESH_PEER_LISTENER_FILE` alongside the seeded declaration.
The version-1 settings contract comes from Spanopticon. Tenant and sorted
pins must match; certificates/key/CA must load before the listener starts. TLS 1.3
requires a client certificate and its Ed25519 pin must be stored for that tenant.
No listener settings means no listener. Every handshake rechecks stored state
and compatibility; it does not create or require a grant. Inventory updates and
`plane.peer.handshaken.v1` facts share one transaction. Refused unknown pins are
recorded only as outbox facts, never seeded as trusted peers. No consumer is added.

Existing operator authorization protects `/api/v1/peers` and POST/DELETE
`/api/v1/peers/grants`. Grants name a recognized capability with an
explicit expiration. Revocation and reads serialize on the tenant owner lock.
The operator inventory exposes public pins and observation times, never TLS keys.

The mutual-TLS `GET /v1/peer/status` requires a current `status.read`
grant. The four fields are exactly `alive`, `load_band`, `ban_hash`, `computed_at`.
Load is tenant-local active leases compared to enrolled devices: idle at zero
active leases; full at/above capacity; low below half; busy otherwise; unknown for
invalid inputs. Counts and source records never leave this endpoint. This coarse
signal is not a capacity offer or scheduling promise.

The ban hash comes from User #108 on every granted read. Configure
`HYPERMESH_PEER_BAN_DIGEST_URL` to User's private HTTPS endpoint and
`HYPERMESH_PEER_BAN_TOKEN_FILE` to the separately delivered Plane credential.
User must explicitly allow the Plane's tenant. Missing configuration disables
status export; unavailable, malformed, oversized, future or older-than-15-second
hashes fail closed. Each successful read updates the peer's last status-read time;
a grant expiring during the upstream request is refused. No billing meter is
enabled by this status digest. Digest billing activation remains disabled.


## Pending peer lease requests

Submit `POST /v1/peer/lease-requests` on the private mutual-TLS listener. The
client certificate pin must appear in the current listener declaration and the
tenant inventory, with an unexpired `lease.request` grant. Use a UUID
`Idempotency-Key` header. The JSON body supplies `kind`, `reserved_hours`
(an integer from 1 to 720), and either `class_id` for `p1_hardware` or
`catalog_id` for `p2_loaded_model`.

The owner stores the request and returns HTTP 202 with `request_id` and
`status: "pending"`. While the grant is live, repeating the same terms under
the same key returns the same result. Changing the terms returns HTTP 409.
Revoking the grant, disabling the peer, or removing its pin from the listener
declaration blocks further submissions. Previously stored requests remain.

Pending requests reserve no capacity and issue no lease, ticket, or financial
obligation. Renter identity and settlement are outside the pending-request interface.
