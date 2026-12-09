# Atomic companion recreation

`POST /hypermesh/bots/{source}/recreate` uses the same owner-session and tenant
binding as bot enrollment. The body contains `operation_id`, `action` (`clone`
or `restore`), and the new local `session_id`. Restoration requires a stopped
source. Both operations require a currently valid source assignment and an
unrevoked isolated Linux bot; a missing/expired grant is refused.

The source row is locked, owner identity is checked again, and the current time
is sampled before evaluating the grant. In that same transaction Plane creates
a new bot identity, credential and assignment and records the operation ID on
the source. The new assignment cannot outlive the source grant. Only deployment
mode, platform and advertised capabilities are copied. Tasks, connection state,
local consent and credentials are not copied. The child starts paused.

The response uses the enrollment shape: public `bot` status and a one-time
`credential`. The host-side Visor broker retains that credential privately and
never sends it into the guest. This endpoint does not deliver tasks or bypass
Conductor/AIuditor, local consent, or per-request assignment checks.

Duplicate operation IDs return 409 rather than issue another credential. After
an uncertain response, the caller must inspect owned bots; it must not retry
with a new operation ID automatically. History is bounded at 128 attempts per
source. Transaction failure rolls back both the child and the source marker.

This is the Plane boundary for Visor. Guest wiring stays in Visor; no
Gateway change or deployment promotion is included here.
