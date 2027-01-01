# Organization API keys

Plane migration 0070 adds organization, network, authority generation, expiry and
issuance bindings to api_keys. Unbound legacy rows cannot be used as scoped keys.
See the [startup consumer contract](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
and [startup consumer spec](https://github.com/hyperme-sh/spanopticon/blob/main/docs/startup-consumer-nightly.md).

Send an organization tenant-session bearer and matching X-Tenant-ID. User's
current key-authority decision gates read, mint, manage and use. Smoke sessions,
service, IR, network and deployment issuance and unbound identities cannot use these routes.
Set API_KEYS_USER_AUTHORITY_URL to the User HTTPS origin, optionally
API_KEYS_USER_AUTHORITY_CA_FILE, and API_KEYS_AUTHORITY_TOKEN_FILE to a private
file containing the 64 hexadecimal characters of the dedicated User credential.

* POST /api/v1/api-keys accepts name, purpose (renter only), scopes (must be
  empty) and optional future expires_at. 201 includes api_key and secret_plaintext
  once. Send a stable UUID Idempotency-Key to prevent duplicate active issuance.
  A conflict returns 409 without returning the secret. Compare metadata and
  validate the key from the dedicated vault slot before reusing an existing key.
  Stop if either binding differs or the secret is unavailable.
* GET /api/v1/api-keys lists metadata for this owner, or this organization for
  administrators. PATCH /api/v1/api-keys/{id} renames via name. DELETE revokes
  and unpublishes the fingerprint. Both operations require current authority.
* Gateway and Edge send X-Internal-Token from API_KEYS_INTERNAL_TOKEN to
  POST /api/v1/internal/validate with tenant_id and api_key. A valid response
  carries key_id, purpose, scopes, tenant_id, scope_kind and organization_id.
  POST /api/v1/internal/touch accepts key_id with X-Tenant-ID and returns 204.
  Both check current owner authority and stamp only active keys. Gateway filters
  tickets using organization_id. No model name is accepted as a substitute for
  the organization grant.

Gateway ticket pulls and the internal renter key index expose organization
keys only in organization_keys with tenant_id, organization_id, fingerprint
and kind. Legacy arrays never authorize a scoped key. Gateway must require
remote validation and enforce ticket organization before consuming this field.
See [Gateway #164](https://github.com/hyperme-sh/gateway/issues/164).

Plane requires `USER_SCOPED_AUTHORITY_REQUIRED=1` for organization key
validation and touch. Without scoped authority, validation returns invalid
and no last-use timestamp is recorded.

## TEST Gateway control

The TEST Compose fixture accepts PLANE_TEST_GATEWAY_CONTROL only with the
declared tenant and organization UUID pair under the existing TEST issuer,
database and marketplace checks. Plane creates the active control separately
from the startup renter and the inactive isolation tenant. A conflicting or
disabled row rolls back the transaction. Only the marketplace receives payer
setup. An additional fixed
PLANE_TEST_GATEWAY_CONTROL_SUBJECT opts in to a separate non-purchasing
member. The private User scope lookup checks the current membership, bans
and account state on each request. Reconciliation never restores a revoked
membership. This grants no startup lease, key, ticket or purchasing rights.

The TEST control insert binds the user and tenant as UUIDs and the broker
subject as text. PostgreSQL can then reuse the subject in the retirement
checks and the user insert without conflicting parameter types.

## Account closure

Plane exposes POST operations under `/api/v1/api-keys/internal/` using the existing
account coordinator contract. The guard calls `account-status` with a key ID.
The operations caller submits the exact subject and original closure time to
`owner-inventory`, `close-owner` and `purge-owner`. Plane verifies the permit
with the coordinator. Inventory across tenants returns only tenant, key ID,
purpose and fingerprint. Other calls require one tenant header.

Migration 0091 records a permanent closure marker. Issuance and closure take
the same transaction lock per tenant and subject. Revocation updates discovery
in the same commit. Repeating closure with its original timestamp returns the
inventory again. Purge requires a completed key inventory and permission to
erase, and leaves the marker in place.

User requests `POST /api/v1/hypermesh/internal/user/key-owner` using the
organization directory credential, matching tenant header, subject, network,
nullable organization and request ID. The response echoes the query with
boolean admin, readable and purchase facts. The snapshot checks platform and
tenant bans, account closure and current network membership. Administration
does not imply permission to spend. User retains the key scope policy.
