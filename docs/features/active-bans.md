# User active-ban lookup

For [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
User calls `POST /api/v1/hypermesh/internal/user/active-ban` over private HTTPS
with its own `PLANE_USER_BANS_TOKEN` bearer and one canonical `X-Tenant-ID`.
The JSON object contains `tenant_id` matching that header, `request_id` and
three required arrays `users`, `groups` and `devices`. Each array accepts at
most 16 identifiers. All identifiers are nonzero UUIDs.

Plane sets transaction-local tenant scope and checks the active tenant and
unlifted rows in one read-only snapshot. Each ID matches only its own kind.
A successful no-store response contains exactly `tenant_id`, `request_id`
and boolean `banned`. Empty lists match nothing. Unknown or inactive tenants
and database errors return 503. A missing or mismatched response never
authorizes a host. The predicate conveys no membership or role grant.

Keep the credential unset until Plane owns the authoritative ban writes for
the deployment. This endpoint alone does not switch existing host admission.

## Network authority

Migration 0064 adds the network registry, tenant assignments and network admin
grants needed for operator checks. Plane resolves the network under transaction-local
`app.current_tenant_id` and scopes network and grant access with
`app.current_network_id`. Admin grants require a platform identity. A grant
alone cannot authorize a ban change. The operator path must also check current
network, tenant and actor status and bans before writing the change and audit
record together. The migration creates no assignments or grants.

## Internal ban transactions

Plane's internal store takes a verified operator subject, resolves the active
tenant's network, then clears tenant scope to check the active platform user
and enabled network grant. Only the scoped `authority_*` tables grant access.
Under tenant scope it checks both platform and tenant user IDs for active bans.
Each create or lift and its audit row commit in one serializable transaction.
A failed audit, revoked grant or transaction conflict aborts the change.

## Private User writes

Over private HTTPS, User sends the dedicated `PLANE_USER_BAN_WRITE_TOKEN`
as a bearer, the original tenant-session JWT in `X-Operator-Session` and
one canonical `X-Tenant-ID`. Treat both credentials as secrets. Plane checks
the signed session and requires every tenant claim to match the header and
body. The signed subject supplies the audit actor. The lookup credential
cannot authorize changes.

- POST `/api/v1/hypermesh/internal/user/bans` with `tenant_id`, `reason`,
  `subject_kind` (user, group or device), `subject_id` and optional `subject_label`.
- POST `/api/v1/hypermesh/internal/user/bans/{ban_id}/lift` with `tenant_id` and `reason`.

Both return the committed ban record with HTTP 200 and no-store. An existing
active ban returns 409 on create. An absent or already lifted ban returns
404 on lift. Authorization failures return 403 and unavailable operations
return 503. Reconcile ambiguous outcomes before retrying. Leave both
credentials unset pending live authority provisioning and the User adapter.
