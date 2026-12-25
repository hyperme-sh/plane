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

Only the trusted ACL verifier receives PLANE_ACL_KEYRING_TOKEN. It verifies
signatures, history and ciphertext before submitting any change. POST to
/api/v1/hypermesh/internal/acl/keyring/read with a P-384 principal, observe
with an additional verified head, or change with head, kind (wraps or recovery),
expected_generation and lowercase hexadecimal ciphertext (up to 8 MiB decoded).
A generation conflict commits the newer verified floor and returns 409. Empty
ciphertext retains a generation marker. Re-read and re-verify after a conflict
or lost response. Never retry a signed write automatically.

POST /api/v1/hypermesh/internal/payments/{tenant}/payer accepts a subject
and requires PLANE_PAYMENT_PAYER_TOKEN. A single read-only snapshot resolves
a user ID, issuer subject or recorded API key creator to user_id and subject.
The response repeats actor and tenant_id. Missing bindings return two nulls.
Conflicting identities return 409. This lookup attributes historical payments
and grants no authority to initiate a charge or use a revoked key.

The Payment webhook verifier uses a distinct PLANE_PAYMENT_WEBHOOK_TOKEN for
GET /api/v1/hypermesh/internal/payments/webhook-settings over private HTTPS.
Pass tenant for one tenant. For the shared webhook, omit tenant and follow
next_after as after until null, even for empty pages. Each page checks up to
64 registered tenants in order under their individual tenant settings. The
bindings contain only tenant_id and secret. Never log or persist responses.
Duplicate nonempty settings fail closed. Platform secrets stay in Payment.

The [credential-source operations](../../../docs/features/acl-credential-source.md)
use PLANE_ACL_CREDENTIAL_TOKEN and a fixed tenant and source binding. Only
the ACL verifier can read protected history and confirm verified heads.

The [ACL journal operations](../../../docs/features/acl-journals.md) use
PLANE_ACL_JOURNAL_TOKEN for scoped contact, forum, delegation and media
changes. Keep this credential separate from credential-source access.
