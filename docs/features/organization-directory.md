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
