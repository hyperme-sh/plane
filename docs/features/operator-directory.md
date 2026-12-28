# Operator directory edits

For [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md),
User sends POST requests to `/api/v1/hypermesh/internal/user/operator/`
with the dedicated `PLANE_USER_OPERATOR_EDIT_TOKEN`. The caller supplies
the tenant JWT in `X-Operator-Session`, the reason, target user ID and
tenant ID matching the tenant header. Plane verifies the session, derives the actor and rechecks live network administrator
authority and bans inside the serializable transaction.

* `membership` accepts a group name and `op` (add or remove). Each request
  records an audit entry. Only changes enqueue membership events. The
  operator subject belongs in the audit row, not a tenant user ID field.
* `role` accepts a role ID in the target tenant.

A missing user returns 404. An unavailable group or role returns 409 so
User can distinguish the reference error and preserve its public 404.
Audit failures roll back the edit and any outbox row.

POST `audit` under the same prefix requires `PLANE_USER_OPERATOR_AUDIT_TOKEN`
and the signed operator session. Plane checks live authority and bans before
reading the requested tenant. Pages contain tenant_id, limit (1–200), offset
and items ordered by descending creation time then descending audit UUID.
