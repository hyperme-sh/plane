# Storage recovery metadata

This [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md)
contract implements [Plane #59](https://github.com/hyperme-sh/plane/issues/59)
for Storage. ACL authorizes grants and Storage verifies signatures. Plane
owns all database operations. Encrypted bytes remain in the tenant provider.

Storage calls HTTPS POST under `/api/v1/hypermesh/internal/storage/recovery/`.
Use one dedicated `Authorization: Bearer` credential from `PLANE_STORAGE_MEDIA_TOKEN`.
Plane requires matching `PLANE_STORAGE_MEDIA_TENANT_ID`,
`PLANE_STORAGE_MEDIA_ISSUER_ID` and `PLANE_STORAGE_MEDIA_SOURCE_ID`.
No browser or other service receives this token. Configure one protected domain
per binding. Disable any old direct writers before enabling this service.

All requests include canonical UUID strings `tenant`, `issuer`, `source`,
the SEA `owner` and its `object` (media or group set). The object identifier
must encode the same owner. Use the signed grant values only.

- `allocate` adds `allocation` (UUID), `policyDigest`, `bindingDigest` (ownership
  or creation), integer Unix seconds `issuedAt` and `expiresAt`, and a group
  `predicate` only for sets. Equivalent retries return the original allocation.
- `observe` adds the provider fingerprint `location`. It never changes state.
- `reference` additionally supplies `kind` (ciphertext or wrap), `digest` and
  byte `length`. This binds the provider and charges quota before create-only
  provider writes. Recheck active state after provider access.
- `retire` takes the location and verified deletion `command`. Phase 1
  returns the references Storage must tombstone. Media keys share bytes by
  tenant, provider, kind and digest. Only the last reference is returned.
  Group wrap keys include the set ID, so every retiring set returns all its
  wraps even when a different set has identical bytes. The permanent set
  phase prevents reuse of those keys. Existing digest-wide retirement
  markers remain enforced. Retry with the same command on interruption.
- `finish` takes the same input after all provider tombstones succeed and
  releases remaining charges. Phase 2 is permanent and repeatable.

Each operation locks the active tenant, scopes row policies, and returns one
typed snapshot with the original allocation, phase, command, providerLocation,
references, quota and ownerActive. Hash fields are lowercase hex. The limits
are 64 active allocations per family, 128 wraps per media item, 4096 per set,
8 ciphertext allocations and 64 MiB per owner, and 256 MiB ciphertext per
tenant. Refusals use 403 (scope or quota), 404 (missing), 409 (conflict),
422 (invalid request) or 503 (unavailable). Never use a partial response.

## Browser write capacity

The same Storage credential may POST `reserve` with only the configured
tenant UUID, signed SEA owner, lowercase hex SHA-256 slot and integer byte
length. Storage derives the slot from provider location, physical object or
record key and previous record revision. No payload or record name enters
Plane. A 200 echoes the reservation after commit. Refuse writes on any other
response. Concurrent reservations serialize on the tenant. The separate
browser budget caps each owner at 512 slots and 64 MiB and the tenant at 2048
slots and 256 MiB. An object retry or conditional record retry charges at most
its largest attempt. Each new revision consumes a new slot. Charges survive
provider failure and never decrease automatically.

Plane refuses a media credential shared with another Plane or Hypermesh token
at startup. Keep `HYPERMESH_MODEL_UPLOAD_BROKER_KEY` distinct from the media
token. Both services reject reuse after rotation. Provide distinct service credentials and readable token files.

Generate PLANE_STORAGE_MEDIA_TOKEN from 32 cryptographically random bytes
encoded as 64 lowercase hex characters. Provision the same dedicated value
through the owner secret store in Plane and Storage. Do not use passwords or
repeated placeholders. Plane rejects malformed values during startup and
checks again on each operation after rotation. An absent value leaves recovery
disabled. Each worker allows eight failed authentication attempts per transport
peer in ten seconds across the recovery routes. Further attempts return 429
with Retry-After until that window ends.
