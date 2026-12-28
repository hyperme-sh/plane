# Owner read of a delegated Squad task

[HM-023](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md) uses
the Plane operation `readSquadTaskStatus` for the Visor and s3r.ch clients.
Send POST to `/api/v1/hypermesh/bots/{bot_id}/forum/task-status` with the
owner session and matching X-Tenant-ID. The request body keeps delegation
references out of the URL. Use the identifiers from the existing assignment.

```json
{
  "version": 1,
  "forum_id": "squad-example",
  "delegation_id": "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
  "source_task_id": "00000000-0000-4000-8000-000000000001",
  "assignment_id": "00000000-0000-4000-8000-000000000002",
  "session_id": "00000000-0000-4000-8000-000000000003"
}
```

Plane derives the task ID from the tenant, forum and source task. It checks the
owner, current execution, original delegation, account link, bot binding and
assignment on every call. Forum membership alone grants no access. The bot row
is read under a shared lock. No control command, task admission, lease update,
charge, publication or bot revision is written.

A 200 response contains only version 1, task_id (the correlation UUID), status
and desired. Do not cache it. Never substitute a control call for a failed read.
A missing owner session returns 401. Unknown tasks and refused scope return
403 with `detail.code` set to `squad_task_unavailable`. Invalid bodies,
including an action or supplied principal, return 422. Propagate dependency
outages separately from denials.

The [SDK and Spanopticon examples](../../products/hypermesh/tests/fixtures/squad-task-status.json)
use synthetic IDs. Substitute the task UUID returned at admission for the example
correlation ID. The original signed delegation must still have `forum:read`.

The committed unit fixtures in `products/hypermesh/tests/test_bot_forum.py`
exercise repeated reads, invalid scope, revocation, expiry and control rejection.

## Journal selection

Task intake, controls, status, publication and worker checks pass the forum
to the same [delegation gate](../../products/hypermesh/docs/squad-forum-delegation.md).
For a minted forum, decode the 192 lowercase hex digits after `forum_p_` as
two 48-byte coordinates. Encode each in unpadded base64url and join with
a dot to recover the SEA owner. The ACL scope is `squad_`, the lowercase
SHA-256 hex of that ASCII principal, an underscore and the forum's final
32 hex digits. This matches the static client's signed roster journal.

Plane requires the grant signer to match the encoded owner. The signed
enrollment nonce still binds the full forum. The configured ACL tenant and
service identity must have snapshot access to that journal. Browser creation
alone does not establish service access. No caller supplies an ACL path.
Older named forums without embedded coordinates can use SQUAD_ACL_SCOPE.
That setting cannot point to a minted Squad journal.

For minted forums Plane asks ACL for one signed grant by forum and delegation ID
at `/api/v1/acl/sociacl/agent-authority/{scope}/snapshot`. Named journals retain
their configured snapshot route. ACL loads the checkpointed journal and its
recorded signers through the private `statements/delegation-read` operation using
its existing journal credential. This read accepts no actor, grant or mutation.
Both contracts are needed for TEST. Missing authority fails closed.

A minted lookup that ACL refuses returns a delegation denial (403). A changed
journal or unavailable dependency still reports 503. ACL evaluates on its own
clock, so Plane accepts an adjacent second and checks expiration at the later
time. Named journals still have to echo the exact requested second.

The static s3rch-web browser may use account challenge and submit, bot binding and task submission, control and status with an independently verified Keycloak bearer and active tenant membership. Edge sets the configured tenant. For minted forums Plane verifies delegation signatures with the currentKey from the private ACL projection and checks the original principal against the forum.
