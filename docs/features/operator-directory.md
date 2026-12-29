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

POST `/api/v1/hypermesh/internal/user/bans/history` requires the signed
operator session and `PLANE_USER_BAN_HISTORY_TOKEN`. Each call rechecks live
authority. Optional subject_kind and subject_id filters include lifted bans.
Pages return up to 100 records ordered by creation time and UUID ascending.
When more is true, send the last created_at and id as after on the next call.

POST `/api/v1/hypermesh/internal/user/operator/users` requires
`PLANE_USER_OPERATOR_DIRECTORY_TOKEN` and a signed tenant session.
Plane checks current network authority and returns nondeleted tenant users
with their active user bans in one snapshot. Search matches email or either
name, ordered by email then ID. Pages include total even beyond the last row.

POST `/api/v1/hypermesh/internal/user/operator/organizations` uses the same
operator directory credential and signed session as operator user search.
Plane checks current authority and bans in the transaction that reads the
tenant organization page. The ordinary organization search remains separate.

Manually dispatch **Standalone plane integration** to run
`operator-directory-postgres` on an isolated PostgreSQL fixture. The job
checks ban history, user search and organization search, including loss of
authority between requests. It does not contact TEST or production.

POST `/api/v1/hypermesh/internal/user/operator/authority` checks the signed
session and current network grant for User console and plugin reads. The
operator directory credential identifies User. Only tenant_id is accepted
in the body. The response names the tenant and verified subject for that
request. Edits continue to check authority in their own transactions.

POST `model-preference/clear` removes only the target user's top-level
`model_name` preference. Plane records `clear_model_preference` in the same
transaction, even when the preference was already absent. The response
contains the tenant ID, user ID and a null `model_name`.

POST `soft-delete` deactivates a tenant user and records the deletion
timestamp and operator audit together. The response includes the stored
timestamp and whether an active user ban exists. The operation never
changes bans. A missing or previously deleted target returns 404.

POST `suspend` records a temporary device or contract action in the
tenant audit. It does not execute the action or change bans. In place
of a user ID it accepts a subject kind, subject ID and verb. The response
includes the recorded action and the tenant's total ban rows, including
lifted bans.

POST `reset-recipient` checks the signed operator's current grant, active
tenant, target account and email using the directory read token. It returns
the stored email and IDs without disclosing the identity provider subject.
The private reset authority independently checks the binding before sending.

After the provider confirms delivery acceptance, User calls POST
`reset-mail-audit` with the edit token, target ID and reason. Plane checks
current authority again and records a fixed password reset mail audit.
Sending and recording are separate operations. An audit failure cannot
undo a provider request.
