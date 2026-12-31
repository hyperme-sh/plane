# User group membership

For [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
User can resolve one ACL membership via private HTTPS POST
`/api/v1/hypermesh/internal/user/group-membership` with a dedicated
`PLANE_USER_MEMBERSHIP_TOKEN` bearer. User authenticates ACL and verifies the
tenant before forwarding the tenant UUID (`tenant_id`), group UUID (`group_id`)
and verified identity provider subject (`subject`).

Plane returns only `{"member": true}` or `{"member": false}`. Each request checks
the membership, user and group in the same tenant against migration 0053.
Inactive and deleted users do not qualify. A 503 means the caller cannot
obtain a decision. Never cache an earlier grant or fall back to SQL.

## Membership changes

User verifies the caller and current administrator authority before calling
`POST /api/v1/hypermesh/internal/user/group-membership/change` over HTTPS.
The separate bearer `PLANE_USER_MEMBERSHIP_WRITE_TOKEN` and one
`X-Tenant-ID` matching the body are required. Send `tenant_id`, `user_id`,
`group_id`, `operation` (add or remove), and `actor_id` (the authenticated
subject as a UUID, or null for a non-UUID subject). Never forward the ACL
lookup credential. This operation grants no public access.

Plane checks the active tenant and same-tenant user and group. Adds require
an active, undeleted user. Removal also works after deactivation. Success
returns the membership UUID as `id` after committing the row change and
the User directory event together. Each re-add gets a fresh ID. Duplicate
adds return 409 and absent removals return 404. After an ambiguous transport
failure, reconcile current membership before issuing another change.
No User traffic switches with this contract.

The Plane membership relay uses `HYPERMESH_EVENTS_INGEST_URL` and the User
producer credential `USER_EVENTS_PRODUCER_TOKEN`. Configure both before
switching writes. Without them events remain pending. The relay sends only
User membership facts and retries failed deliveries with the original event ID.

## Group directory

User verifies caller access before using either private HTTPS POST under
`/api/v1/hypermesh/internal/user`. Both require a dedicated
`PLANE_USER_GROUP_DIRECTORY_TOKEN`, one `X-Tenant-ID` matching the body
`tenant_id`, and an active tenant. Neither membership check nor write tokens
authorize directory reads. Each response echoes tenant and target IDs and
uses `Cache-Control: no-store`.

* `/group-members` accepts `group_id`, `limit` (1–500, default 50) and
  `offset` (default 0). It returns the requested page in email and user ID
  order with the total from the same snapshot. Deleted users are excluded.
  Inactive users remain visible with their status for administration.
* `/user-groups` accepts `user_id` and returns all assigned groups in name
  and ID order for the existing unpaginated User API.

An absent target returns 404. A target with no memberships returns empty
`items`. Treat a storage error as unavailable and never as an empty directory.

The same private directory credential and tenant checks cover group metadata.

* `/group-detail` takes `tenant_id` and `group_id`. It returns the group ID,
  tenant ID, name, description and role ID. A missing or foreign group returns 404.
* `/group-search` takes `tenant_id`, optional `q` (up to 256 characters),
  `limit` (1–500, default 50) and `offset` (default 0). It trims the search
  term for PostgreSQL ILIKE matching on name or description, preserving wildcard
  behavior. It echoes the original query and page parameters with the tenant ID,
  total and group records ordered by name then ID from one read-only snapshot.

### Group creation

User checks live administrator authority before calling
`POST /api/v1/hypermesh/internal/user/group-create` with the separate
`PLANE_USER_GROUP_CREATE_TOKEN`. The body contains `tenant_id`, `role_id`,
`name` (1–255 characters) and optional `description` (up to 2000 characters).
The tenant header must match. Plane locks the active tenant and its role
during insertion and returns the new group with its generated ID. Missing
or foreign roles return 404. A duplicate tenant group name returns 409
without changing the existing group. Creating a group adds no members.

## Tenant user list

After authorizing the caller, User sends a POST to
`/api/v1/hypermesh/internal/user/tenant-users` with its dedicated
`PLANE_USER_TENANT_DIRECTORY_TOKEN` and an `X-Tenant-ID` matching
`tenant_id`. Plane reads an active tenant in one read-only snapshot.
The response echoes the tenant, search text (`q`), offset and limit
alongside `total` and `items`. The default page contains up to 50 users.
A limit of zero returns only the count and an empty list. The maximum is 500.

The list includes inactive users and excludes deleted users. Search matches
email, first name or last name case-insensitively. Results sort by email
then ID. Each item contains the public User fields without login subjects
or passwords.

## Tenant role changes

After checking current administrator authority, User sends
`POST /api/v1/hypermesh/internal/user/tenant-role` with
`PLANE_USER_TENANT_ROLE_TOKEN`, a matching tenant header, and
`tenant_id`, `user_id`, `role_id` and `operation` (`assign` or `remove`).
Plane locks the active tenant, non-deleted user and tenant role in one
transaction. Removal requires the exact current role. The response echoes
the request and includes the updated public `user` fields.

A missing user returns 404. A missing or foreign role returns 424 so User
can distinguish the two public 404 messages. Duplicate assignment and
removal of a different role return 409. Operator edits remain separate.

## Current tenant profile

User sends the authenticated subject and matched tenant as `subject` and
`tenant_id` to `POST /api/v1/hypermesh/internal/user/tenant-profile`.
The tenant directory credential and matching tenant header are required.
Plane checks the active tenant and exact subject binding in one read-only
snapshot. It echoes both inputs and returns the directory fields in `user`,
or null for an absent, inactive or deleted profile. It never provisions
a user or substitutes an email address or local ID for the subject.

## Tenant discovery

User can POST one verified subject and 1–128 distinct candidate tenant IDs
to `/api/v1/hypermesh/internal/user/tenant-profiles` with the directory
credential and matching comma-separated `X-Tenant-IDs`. Plane checks each
tenant in its own row security scope within one read-only snapshot. The
reply echoes the request with an ordered boolean list named `active`.
Inactive tenants, inactive or deleted users and missing bindings yield false.
