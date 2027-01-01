# Organization memberships

See the [shared membership contract](https://github.com/hyperme-sh/docs/blob/main/architecture/organization-memberships.md) for User and Plane responsibilities.

[Plane #270](https://github.com/hyperme-sh/plane/issues/270) uses the same
`identity_org_memberships` rows as member organization discovery. The
private User listener
forwards POST requests under `/api/v1/hypermesh/internal/user/` with the
matching tenant header.

* `organization-member` reads one active subject binding. User checks the
  actor and bans before using the returned role and purchase permission.
* `organization-members` checks administrator authority and lists grants
  including disabled rows. Both reads use `PLANE_USER_ORG_DIRECTORY_TOKEN`.
* `organization-membership/change` uses `PLANE_USER_MEMBERSHIP_WRITE_TOKEN`.
  The verified subject identifies the administrator. A set requires active
  tenant and platform identities for the target. The transaction locks the
  tenant profile before checking other memberships. Only tenant or network
  administrators can invite an existing member into another organization.
  A revoke disables only the selected grant and preserves its stored role.

The API echoes the submitted scope. User retains public authorization and
must switch its membership consumers before enabling full User in TEST.

For billing selection, `organization-member` accepts `purchase_only=true`
and a specific or null organization ID. It returns up to two current
purchasing organization IDs so User can distinguish no grant, one grant
and ambiguous selection without downloading all memberships.

Plane applies 0088 once with legacy User writers stopped. When the shared
schema contains User's organization_memberships, that table is authoritative
for all tenants. Plane copies roles, purchase rights and enabled state and
disables grants missing from User. A Plane-only installation retains its own
grants. A separate legacy database must be consolidated into the shared schema
before upgrade. Absence of the table does not prove a separate source is empty.
Keep full User disabled until the source and migration have been verified.
