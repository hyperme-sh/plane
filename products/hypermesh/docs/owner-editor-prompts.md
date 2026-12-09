# Owner-admitted editor turns

`POST /api/v1/hypermesh/bots/{bot_id}/owner-prompt` uses the current owner session,
not the machine credential. Its version 1 body contains request/device/assignment/
session/task UUIDs and the SHA-256 of the exact Conductor submission bytes. The
owner must match the current completed host registration and existing bot binding.
The existing bot must advertise `prompt`, have current local consent and heartbeat,
and have no queued or delivered work. This endpoint does not create enrollment,
assignment, consent, routing rules or another queue.

Admission atomically records and delivers one task on the current bot connection.
No prompt text or credential is stored in that task. Duplicate IDs are refused.
An admitted editor turn has a five-minute deadline. A lost handoff becomes
unknown; it is never requeued. Conductor's existing machine operation validates
the exact digest and current assignment before dispatch through AIuditor. Its
completion or cancellation releases this editor task with completed or unknown
status. Current owner cancellation, pause, revocation and heartbeat expiry still
apply. Status/list responses retain the existing bounded metadata-only schema.

This is the Plane adapter for Visor and hypermesh-vscode. Unit and route
contracts cover owner/host binding, current consent, exact bytes, duplicates,
completion and abandoned admission. No version or publication change is included.
