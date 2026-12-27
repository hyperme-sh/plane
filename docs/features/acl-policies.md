# ACL policy storage

[HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md)
uses the same migration 0054 rules as [user creation](acl-user-created.md).
ACL authenticates the user, checks tenant membership and management
permission, and evaluates Casbin decisions. Plane persists the rules.

Send private HTTPS POSTs under `/api/v1/hypermesh/internal/acl/policies`.
Use one canonical `X-Tenant-ID` matching the body UUID `tenant_id`.

* `/list` takes only the tenant and requires `PLANE_ACL_POLICY_READ_TOKEN`.
  The response contains the tenant and the complete `rules` array ordered by
  ID. ACL must refuse enforcement if the snapshot is missing or invalid.
* `/add` and `/remove` require `PLANE_ACL_POLICY_WRITE_TOKEN`, the authenticated
  `actor_sub`, `ptype`, and a `rule` array of one to six strings. The response
  contains the tenant and the affected `rule` with ID, type and v0 through v5.
  Omitted values are null. Empty strings are distinct. Adding an exact
  match returns the original row. Removal returns 404 for an absent match.

The active tenant row serializes mutations. Each mutation commits with an
`acl.policy.updated.v1` outbox event using the ACL row, operation and actor
identity. Repeating an add by the same actor while that row exists does
not enqueue a second notification. Re-read after uncertain writes.

Keep both credentials absent until ACL is ready to switch all policy
writers and readers together. This contract does not activate delivery.
