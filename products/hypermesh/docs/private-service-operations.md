# Private service operations

Each bearer below grants one operation family under
`/api/v1/hypermesh/internal`. Use distinct credentials over private HTTPS.
Leave them unset until the associated historical rows are reconciled and
all writers for that data have moved. An empty baseline cannot establish that
a subject is active, a checkpoint is unused or a tenant lacks settings.

| Credential | Method and path | Contract |
| --- | --- | --- |
| PLANE_USER_STATUS_TOKEN | POST /user/status | Exact person subject to blocked boolean. GET /user/status/ready checks visibility. |
| PLANE_ACL_CHECKPOINT_TOKEN | POST /acl/checkpoints/consume | request_hash, consumed_at and timeout_ms to committed hash and consumed flag. Reuse returns 409. Never retry an uncertain result to authorize signing. |
| PLANE_PAYMENT_SETTINGS_TOKEN | GET /payments/{tenant}/provider-settings | Tenant UUID, configured boolean and nullable private provider key. Refuses multiple rows. Never cache or log this response. |

The private User password authority alone holds PLANE_USER_RESET_TOKEN.
GET /api/v1/hypermesh/internal/user/reset-target/ready checks query access.
POST /api/v1/hypermesh/internal/user/reset-target accepts tenant_id, user_id
and email. Only an active matching identity in an active tenant returns its
bound subject and canonical email. Plane never triggers a password action.
