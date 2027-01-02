# Gateway index

GET /api/v1/hypermesh/internal/renter-key-index accepts only svc-gateway
with plane.gateway.index for plane. It spans tenants. Ticket pulls and
registration retain their existing permissions. KEYCLOAK_ISSUER and
KEYCLOAK_JWKS_URL identify the environment. Missing keys from an unavailable
issuer return 503. See [HM-044](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md).

The package and its transitive dependencies resolve the same [Identity source](https://github.com/hyperme-sh/controlplane-identity/pull/81) through the root uv override. The lock records the exact revision for development builds.

The service and its transitive dependencies use the [Identity v0.16.2 Git tag](https://github.com/hyperme-sh/controlplane-identity/tree/v0.16.2). The Python distribution at that tag reports 0.16.1.
