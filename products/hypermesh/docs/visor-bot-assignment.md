# Visor bot assignment contract

`hypermesh_service.bot_assignment` is the transport-independent transition
contract for Visor. The service adapter is mounted under
`/api/v1/hypermesh/bots`. The Visor outbound polling client and owner UI remain
to be connected. No host credential grants bot ownership.

Enrollment binds a bot UUID to a verified tenant and current owner UUID, an
explicit interactive/container mode, platform and bounded capabilities. The
caller generates 32 random credential bytes, encoded as `hm_bot_` plus 64 hex
characters. Only the SHA-256 digest is stored. The bearer is scoped to that bot;
it cannot assign tasks or become a host, account session or local Visor bearer.
Owner operations require independently verified current identity authority.

Every write adapter must lock the bot row, apply one transition, and commit
before returning. In particular it must commit `delivered` before returning a
task. A timeout after delivery is an unknown outcome, never an automatic retry.
The JSON state survives process restart. The PostgreSQL adapter locks one tenant-scoped row and uses a dedicated
transaction. A failed commit propagates as a failed request; the general request
middleware cannot turn it into successful delivery. Row-level security also
requires the bound tenant. The additive feature migration keeps previous base
schema identities valid during rolling updates.

Assignments bind a unique UUID and local session UUID for at most one hour.
Tasks include their own unique UUID and both assignment/session UUIDs. Repeating
a task ID with identical content returns its existing state; different content
is refused. A bot has at most 256 task records and 256 assignment IDs. Records
are not silently pruned because that would admit duplicate actions. Rotation to
a new enrollment is required at this bound.

A heartbeat is fresh for 15 seconds. New connections and heartbeat gaps clear
consent and make outstanding delivered tasks unknown. Owner resume never grants
local consent. The interactive client must obtain native consent and immediately
pause on physical input, permission loss or lost connectivity. A container must
explicitly enable its unattended policy locally; container mode alone grants no
consent. The client must stop by the earlier of heartbeat authorization expiry
and assignment expiry, even while disconnected.

Pause blocks further delivery. Stop cancels queued work and marks already
issued work unknown. Cancellation of a delivered task requests a stop and waits
for acknowledgment; it does not claim that remote execution has stopped.
Revocation is irreversible and immediately denies further agent operations.
Expiry cancels queued work and marks delivered work unknown. Only the connection
that claimed a still-active task can complete it.

Public status omits credential digests and task payloads. Bot, assignment,
session and task IDs correlate operations without publishing local sockets,
local bearers or prompt contents. Status reads retain the stored revision.

## HTTP operations

Owner endpoints require a tenant-session JWT plus matching `X-Tenant-ID` and
current User identity authority. They do not accept host credentials, raw OIDC,
API-key exchanges, internal tokens or the bot bearer as an owner identity.

- `POST /bots`: mode, platform and capabilities; returns a new bot and its scoped
  credential once. Store that credential locally outside the model context.
- `GET /bots?after=<UUID>`: owner-only status pages with up to 100 bots and an
  optional `next_cursor`. No task payload or credential is returned.
- `POST /bots/{id}/assignment`: assignment UUID, session UUID and Unix expiry.
- `POST /bots/{id}/control`: pause, stop, resume or revoke.
- `POST /bots/{id}/tasks`: task UUID, assignment/session UUIDs, capability, payload.
- `POST /bots/{id}/tasks/{task}/cancel`: requests cancellation.

Agent endpoints require the scoped bot bearer and matching tenant header:
`/bots/{id}/agent/heartbeat`, `/claim`, and `/complete`. The connection UUID is
created per process start. Heartbeat includes explicit local consent. Claim
returns at most one task plus `authorized_until` and current desired state.
Completion names task, connection and terminal status. Clients must obey the
absolute deadline, check current assignment/session before each local action,
and stop immediately on a failed control-plane request. They must not forward
this credential or task payload to another session. The service never opens a
connection to a bot or publishes a local control address.
