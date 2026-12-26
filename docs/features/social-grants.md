# Outbound posting consent

The [Spanopticon connector](https://github.com/hyperme-sh/spanopticon/issues/244)
uses [Plane-owned persistence](https://github.com/hyperme-sh/docs/blob/main/architecture/delivery-shapes.md).
Only the connector sends JSON over private HTTPS to
`/api/v1/hypermesh/internal/social-grants/`. Configure its dedicated
`PLANE_SOCIAL_GRANTS_TOKEN` bearer and the deployment's
`PLANE_SOCIAL_TENANT_ID`. The API stays disabled without credentials.

Every POST includes the active tenant UUID, verified SEA principal, one
destination (`farcaster`, `atproto` or `nostr`), an opaque account UUID and a
fresh grant UUID. Reuse that grant ID for retries only. The connector must
verify ownership and explicit consent for that exact destination before
recording it. Never send provider credentials, access tokens, private keys
or post content to these operations.

- `consent` adds an absolute `expires` time in Unix seconds up to 30 days
  ahead. Identical retries return the same grant. Conflicts return 409.
- `check` returns `allowed` for the exact active binding. Check immediately
  before each delivery and retry. Never cache permission. An in-flight
  external post cannot be recalled by this check.
- `revoke` returns `ok` and preserves the revocation until expiry, including
  across consent retries. An unknown binding returns 404. Discard the
  connector credential separately. A new authorization needs a new grant ID.

Plane serializes checks and changes on the tenant row and prunes expired
rows during subsequent operations. Wrong service or tenant returns 403,
invalid fields return 422 and unavailable storage or credentials return 503.
Any failure prevents delivery. Content limits, rate limits and provider
delivery belong to the connector. This migration never sends a post.
