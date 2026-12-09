# Squad forum bot intents

The forum adapter calls Plane after checking the forum ACL in s3r.ch. It uses the assigned bot, registered host, and Visor session. Routes under `/api/v1/hypermesh/bots/{bot}` are `/forum/tasks` and `/forum/control`.

**Authority** (account link, ACL delegations, bot bindings, removed `hm_fop_` / `hm_fcm_` credentials) is specified in [squad-forum-delegation.md](squad-forum-delegation.md). That page is the contract s3r.ch waits on.

Both intent routes accept version-1 JSON with `forum_id`, `delegation_id`, `source_task_id`, `assignment_id`, and `session_id`. Task intake also takes the assignee SEA `principal` and either `kind: "local"` with `workspace` and `submission_base64`, or `kind: "remote-agent"` with `request_sha256`.
Take the first 16 bytes of SHA-256 over the compact JSON array
`["s3rch-forum-intent-v1", tenant_id, forum_id, source_task_id]` and set the UUID version to 8 and variant to RFC 9562 for the `task_id` field in the exact
Conductor submission. Serialize the payload once
before calculating the digest or encoding the local submission.

Status and mutation responses bind tenant, bot, assignment, session, task and
forum. The owner may send `action: "pause"` or `action: "resume"` to control
the current assignment (owner-only per [squad-forum-delegation.md](squad-forum-delegation.md)), or omit action for its confirmed state. Visor locally
consents and claims before Conductor can execute. The remote-agent path also
requires a dedicated grant and its enrolled credential through Conductor.

Once forum control is authorized through delegation and account link, the enrolled Linux container's
verified Plane owner can send `POST /api/v1/hypermesh/bots/{bot}/forum/container-binding`
with `version: 1`, `forum_id` and `device_id`. The device must be the owner's
currently enrolled model host in that tenant. The binding is immutable and
allows only remote-agent prompt operations for that forum. Local machine
operations still require the interactive machine binding. The container must
grant local consent before delivery, and enrollment and grant checks still
apply to every remote operation.

## Shared sponsor model lease

Renter-container agents require a scoped sponsor grant. The Plane owner
must also own the active model lease. Enroll each agent separately and issue a
`POST /remote-agent/grant` on its assigned bot with a `squad` object containing
`project_id` (the bound forum ID), `model_lease_id`, `model_route` (the lease's
catalog ID), and `max_runs` (the number of admissions this grant may consume).
The grant expiry must fit both the lease and assignment. Retrying the same
grant preserves its identity and consumed runs.

A registered host that requires an owner model lease uses a grant without
`squad`. Plane checks the matching owner lease on that host during operations.

For `POST /remote-agent/operation`, supply those same project, lease and
model route fields with each command. The caller still supplies its enrolled
credential and exact task and operation IDs. Conductor can use the returned
project, route, lease, and expiration for its per-run guard. A `check` renews
only an existing admission and rechecks current authority. It never starts
another run.

Plane serializes admission across all bots in the tenant project and admits
at most two concurrent runs. A successful `begin` consumes one run from the
grant. Completing a run frees its slot once. An uncertain cancellation or a
revoked grant retains the slot until the original reservation expires.
Revoking one grant stops that agent's renewals independently of other grants.
