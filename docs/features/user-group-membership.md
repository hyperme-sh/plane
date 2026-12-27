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
