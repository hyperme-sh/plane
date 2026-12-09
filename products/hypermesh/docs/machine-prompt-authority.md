# Assigned machine prompt authority, version 1

Plane binds Conductor requests to assigned machines. It extends the existing bot row and
queue, with no new credential issuer. A named owner binds an interactive bot to a
completed host registration with `POST /api/v1/hypermesh/bots/{bot}/machine/binding`
(`version: 1`, `device_id`). The verified tenant-session subject must own the
registration; the existing bot owner check also applies. Binding is immutable.
No source or package version changes are required to use this protocol.

`POST .../machine/context` requires the existing `hm_msi_` machine credential and
matching `X-Tenant-ID`. Its body has `version`, `request_id`, `device_id`,
`assignment_id` and `session_id`. Current registration, machine revocation and
assignment checks precede the response. Owner/principal/organization come from
owner state, never caller fields. Context is read-only and usable for permission
previews even while the bot is paused; it cannot authorize execution.

`POST .../machine/operation` adds `task_id`, `operation_id`, `request_sha256` and
`command` (`begin`, `check`, `complete`, `cancel`). The owner must have dispatched
a `prompt` task whose payload is exactly `{"version":1,"request_sha256":"..."}`.
The digest is SHA-256 over the exact UTF-8 Conductor submission bytes, including
its operation and assignment. The task must already be delivered on the current
connection, with current heartbeat/consent and a running assignment. Existing
owner pause, stop, revoke and task cancellation remain authoritative.

Begin consumes one operation and one task atomically on the existing bot row.
The same task cannot start again under another operation ID. Retain consumed IDs
across process restarts; bounded history exhaustion refuses new work. A lost
begin response is uncertain and must not be retried as a fresh invocation.
Check revalidates current authority without starting work. Responses bind the
request nonce, full owner/device/session identity, operation and digest, with a
maximum ten-second validity inside a five-minute operation limit. Consumers
cancel on expired or unavailable checks. Complete records a finished invocation;
cancel records `unknown`, because cancellation cannot undo an operation already
sent. The existing caller still owns task completion/result reporting.

These endpoints do not grant provider usage, native consent or paid work. The
Conductor consumer must retain AIuditor review and destination policy. Machine
credentials and prompt text are never persisted in operation records. Unit and
owner-contract checks cover replay, wrong bindings, pause, revocation and expiry.
