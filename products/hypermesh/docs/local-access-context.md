# Active context for local access

`POST /api/v1/hypermesh/bots/{bot_id}/machine/access-context` accepts the same
version 1 request as the machine context endpoint and authenticates the enrolled
machine against its current completed host registration. It requires the current
assignment, running state, local consent, connection and a fresh heartbeat. Its
response expires at the earlier of the normal context expiry and heartbeat
expiry, and echoes the request nonce.

This response establishes current identity and consent only. It grants no file
access and creates no task or operation. Conductor and AIuditor must independently
check current policy; Visor must enforce the project boundary and OS access at
dispatch. The existing preview context remains available while paused.

This additive contract supports Conductor. Unit and route checks use isolated
state and authenticated storage substitutes, including paused, disconnected and
stale-heartbeat cases.
