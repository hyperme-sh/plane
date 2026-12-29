# Host tenant status

For [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
User posts a tenant UUID, request UUID and boolean `scoped` to
`/api/v1/hypermesh/internal/user/host-tenant` with one matching
`X-Tenant-ID` and the dedicated `PLANE_USER_HOST_TENANT_TOKEN` bearer.
Plane echoes all three fields with `active` in a non-cacheable response.

Scoped status requires an active tenant mapped to an enabled network in
one read-only snapshot. Unscoped status returns the tenant flag or null
for an unknown tenant. Neither mode grants membership or checks bans.
