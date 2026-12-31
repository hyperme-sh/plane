# Organization directory

For [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
User authorizes the caller before sending a private POST under
`/api/v1/hypermesh/internal/user/` with `PLANE_USER_ORG_DIRECTORY_TOKEN`.
The `X-Tenant-ID` header must match the active tenant in `tenant_id`.

* `organization-detail` takes `organization_id` and returns `id`, `tenant_id`
  and `legal_name`. A missing or foreign organization returns 404.
* `organization-search` lists the whole tenant in legal name and ID order.
  The optional `q` (up to 256 characters) is trimmed for PostgreSQL ILIKE
  matching. The result echoes tenant, original query, limit (1–500, default
  50) and offset (default 0). It includes items and total from one read-only
  snapshot. User must never substitute this search for a member-only page.

* `member-organizations` adds the verified `subject` to the search request.
  Plane selects the active tenant profile by exact subject and lists only
  its active organization memberships. The page echoes all request fields
  and includes `profile_active` so User can distinguish a missing profile
  from a member with no organizations. Search preserves whitespace and
  matches legal names case-insensitively. Profile, count and page share
  one read-only snapshot.

## Organization creation and external identity

All operations use the same private prefix and matching active tenant header.
User authorizes the administrator and verifies provider ownership before linking.

* `organization-create` uses `PLANE_USER_ORG_CREATE_TOKEN`. Send a legal name
  of 1–512 characters. Plane assigns an ID and returns the organization.
  Duplicate names within a tenant return 409.
* `organization-idp/link` uses `PLANE_USER_IDP_WRITE_TOKEN`. Send
  `organization_id`, `provider`, normalized `external_key` and `linked_by_sub`.
  Plane locks the tenant and organization and inserts once. The same tenant,
  provider and key cannot be reassigned by another insertion (409).
  `organization-idp/unlink` requires both organization ID and link ID.
* `organization-idp/list` and `organization-idp/match` use
  `PLANE_USER_IDP_READ_TOKEN`. List by organization ID in provider and key
  order. Match by provider and key. Responses omit the linking subject.
  Missing or foreign targets return 404.
