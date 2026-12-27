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
