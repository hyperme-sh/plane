# Owner-bound coding tasks

Coding tasks use the existing bot queue. An interactive bot must advertise
`coding`, have a live assignment, and be bound to a completed host registration
owned by the authenticated initiating user in the same tenant.

`POST /api/v1/hypermesh/bots/{bot_id}/coding-tasks` accepts version 1,
request/device/assignment/session/task UUIDs, an absolute normalized workspace,
and `submission_base64`: the exact bounded machine-ingress JSON bytes. The
submission fixes its operation UUID, class, model destination, prompt and output
budget. It cannot contain arbitrary extra fields or shell instructions outside
untrusted prompt text. Admission does not grant tool access or bypass AIuditor.

Only the enrolled host identity can call `machine/coding-claim` with its current
assignment/session and configured workspace. The normal bot claim route skips
coding tasks. Commit precedes private payload delivery. No delivered task is
requeued, including a lost response. Conductor uses the existing machine
operation endpoint to consume the exact digest and operation once, renew current
authority and complete or cancel. Pause, revocation, expired assignments and
stale heartbeats end execution authority. Reconnect marks unacknowledged work
unknown; it does not retry it.

Status/list responses contain task IDs and bounded status metadata, never the
private payload. Private prompts remain in the existing tenant-scoped bot row,
under its bounded 256-task retention policy; no new log or secondary queue is
created. Claim responses are no-store. Consumers must use the trusted Host
bridge and its configured workspace and model route; output is not execution
authority. Unit and route contracts use isolated in-process doubles.

## Squad worker grants

Add `worker_grant` to an owner-authenticated `POST /{bot_id}/forum/tasks`
request of kind `local`. The existing forum ID is the Squad project ID. The
request still names its source task and the active assignment and session.
Plane checks the owner's linked account, Squad delegation, bot binding, and
enrolled execution device. It stores the grant with that task. An exact retry
returns the same grant ID and worker generation. A grant cannot be added or
replaced by retrying the task. A new assignment has a different generation.

The grant has a nonzero UUID `grant_id`, integer `expires_at_ms` (Unix time),
and at least one of the two scopes below. The declared deadline must fit
within the current assignment.

- `coding` binds `repository` (lowercase GitHub `owner/name`), `issue_number`,
  `base_commit` (full lowercase commit SHA), `actions`, `allowed_destinations`,
  and `max_output_tokens`. Actions are `checkout`, `push_branch`,
  `create_draft_pr`, and `read_ci`. Repository destinations are exact
  `https://github.com` and/or `https://api.github.com` origins. Plane caps the
  bound model submission's output. The repository broker checks the requested
  repository, revision, operation, and destination before using its credentials.
- `browser` binds `browser_session_id` (a nonzero UUID), up to eight canonical
  HTTPS `allowed_origins` (without a path, query, or fragment), and `actions`
  from `navigate` and `read_text`. Include a nondefault port when needed.
  Visor checks the current origin and action at input and owns the isolated
  browser profile. Browser credentials stay with the broker.

For a grant-backed task, claim through `/{bot_id}/machine/coding-claim` with
the exact Plane task ID and worker generation from admission. The successful
claim returns its committed `delivery_id`. A lost claim response stays
uncertain, as for existing coding tasks.

Before a repository or browser operation, use the enrolled machine identity
on `POST /{bot_id}/machine/worker-grant`. The JSON body contains `version`
(1), `request_id` (fresh UUID), `device_id`, `assignment_id`, `session_id`,
`project_id`, the Plane `task_id`, `delivery_id`, `grant_id`, and
`worker_generation`. The response echoes the request and binding, the source
task ID and workspace, and the scope under `grant`. The top-level
`expires_at_ms` is the current authorization deadline, capped by assignment,
heartbeat, delivery, and grant. A consumer must verify the response binding,
check the current grant before each dispatch, and stop pending operations on
refusal, loss of authority, or the deadline. Plane rereads the current
delegation and execution binding on each check. Neither route returns
repository or browser credentials.

The default command is `check` and returns state `active`. Model completion
leaves the scoped task active for the repository broker and handoff. Use
`command: finish` after the admitted work and any model operation complete.
It closes the task and returns state `completed`. An exact finish retry
while the binding is current returns the same terminal state. Later checks
for dispatch are refused.

The owner can revoke the exact grant through
`POST /{bot_id}/forum/worker-grant/revoke` with `version`, `project_id`,
`source_task_id`, and `grant_id`. The same revoke request is safe to retry.
Paused or stopped assignments, task cancellation, expired grants, and
replaced workers all lose access. Model execution retains its own admission
and spend controls.
