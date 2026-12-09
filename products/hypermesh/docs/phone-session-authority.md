# Enrolled phone session authority

Phones remain client machines; they never acquire a host registration or change
the bot's execution-machine binding. An authenticated owner grants one currently
bound phone enrollment access to one existing assigned bot session through
`POST /api/v1/hypermesh/bots/{bot}/phone/grant`. Fields are `version: 1`,
`device_id`, `enrollment_id` (the enrollment request UUID), `assignment_id`,
`session_id`, `expires_at`, and optional `revoke`. The phone and bot must share
the same current owner/tenant. Grants expire no later than the assignment.
Every replacement creates a new grant generation; regranting cannot resume an
operation admitted under a removed grant.

`POST .../phone/operation` takes the phone's native `hm_msi_` bearer credential
and tenant cross-check. Fields are `version: 1`, fresh `request_id`, `device_id`,
`enrollment_id`, `assignment_id`, `session_id`, `task_id`, `operation_id`,
`request_sha256`, and `command` (`begin`, `check`, `complete`, `cancel`). The
credential is introspected only through the enrolled client authority. Current
owner/client state is checked again under the database lock before admission.
No row lock spans the remote credential-authority call.

The owner must already have declared the exact prompt task digest, and the host
must have received it on its current connection. Existing host heartbeat, local
consent, owner pause/stop/revocation, assignment and task checks remain in force.
The response retains the execution host's `device_id` and additionally binds
`caller_device_id` and `caller_enrollment_id`. Operation records bind the caller
and grant generation. Host-only and phone callers cannot take over each other's
operation. Duplicate begin requests never dispatch again; cancellation records
an uncertain outcome, not a guarantee of no effect.

This owner contract supplies no network listener, mesh peer, provider credential,
or phone task-discovery UI. Conductor consumes the owner contract, the deployment provisions the phone peer, and Visor supplies the native client. No release, signing or live provisioning is part of this change.

## Owner prompt admission

`POST /api/v1/hypermesh/bots/{bot_id}/phone/owner-prompt` accepts an owner
session, never a phone machine credential. Its version-1 body contains
`request_id`, `device_id`, `enrollment_id`, `assignment_id`, `session_id`,
`task_id` and `request_sha256`. The device is the phone, not the execution host.

After current phone ownership, host registration and the phone grant are
checked, Plane uses the existing owner-prompt transition to deliver the exact
digest to the current assigned connection. Host consent and heartbeat must be
current and the queue must be idle. No prompt bytes, new queue, worker claim
or execution-host credential are needed. The native phone can then submit its
prepared bytes to Conductor. Admission and submission are not retried after an
uncertain result; abandoned admissions expire under the existing task deadline,
limited further by the phone grant expiry.
