# Current tenant membership

[Startup architecture](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md)
and [Host membership](host-setup.md) describe the TEST service boundary.
Staged User sends a private POST to
`/api/v1/hypermesh/internal/user/tenant-switch-current` with its dedicated
`PLANE_USER_TENANT_SWITCH_TOKEN` bearer, one matching `X-Tenant-ID` and JSON
`tenant_id`, fresh `request_id` and verified issuer `subject` UUIDs.

Plane returns the tenant and request IDs with a nullable `grant`. One read-only
snapshot checks the TEST marketplace, exact subject, active tenant, user and
organization membership, retirement, closure and user or group bans. A tenant
role supplies its name, permissions and tenant groups. A roleless profile gets
only `role_name=user`, its `user_id` and empty `permissions` and `groups`.
There is no email match or platform fallback. A failed read returns 503.

During TEST Compose startup only, the marketplace fixture accepts the catalog
`PLANE_TEST_PRIMARY_PAYER` UUID. It inserts the roleless user and primary
membership together on first creation. Replays never reactivate a disabled
profile or regrant a removed membership. Tenant selection never writes.
