# TEST startup owner operations

Part of FyberLabs/infra#5356, using the [startup consumer contract](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
and the private mapping mounted by FyberLabs/infra#5376.
Only TEST Compose exposes these internal operations. Each requires the
fixed X-Tenant-ID and a distinct bearer credential for that service.

[User](https://github.com/hyperme-sh/user-service/blob/main/docs/features/plane-startup.md#test-startup-owner-and-renter-keys)
posts mapping_sha256 to /api/v1/hypermesh/internal/user/startup/reconcile
or status for the fixed tenant, person and three organizations. Bind adds
subject. Scope adds subject, tenant_id and organization_id and returns
the current non-purchasing membership or null. For the startup owner,
a disabled or deleted platform identity or an active user ban in the
startup tenant on either the tenant or platform ID returns null without
lease information. A separate platform profile is optional.

[ACL](https://github.com/hyperme-sh/acl-service/blob/main/docs/features/staged-startup.md)
uses /api/v1/hypermesh/internal/acl/{tenant}/startup-listing/{person}
with mapping_sha256 in the PUT body or GET query. Only listing creation
for the bound synthetic person is allowed. No general seller privileges,
provider reservations, or real accounts are involved.

The scope response also contains startup_lease_id, null unless the fixed
hyperme.sh organization has its ended synthetic lease. User checks it
before renter key mint and use. TEST billing rejects this tenant regardless
of credential type. Nightly coverage is tracked in hyperme-sh/spanopticon#270.
