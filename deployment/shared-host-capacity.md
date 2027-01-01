# Plane capacity participants

The Plane capacity migration login owns the host_capacity schema in the separate
host_capacity database. Infrastructure provisions the database
and logins. Run `python3 deployment/capacity_participants.py` with the
verified mapping on stdin. The installer initializes the base schema,
certification functions, assignment history and login-scoped discovery
in order as needed. It uses the same transaction for migrations, bindings
and grants. Failure rolls back new changes. A retry preserves reservations
and skips completed migrations. Keep the four SQL files beside the installer.

The participant installer reads the private JSON output of the Infra fleet
generator with --capacity-bindings on stdin. Use the migration login's private
libpq password file. The installer uses verified TLS. It installs the declared
physical slots in one transaction and grants each Plane only its participant
functions. Native certification is available to the TEST participant.
Replaying the identical mapping preserves all reservations. Supply the full current TEST set,
starting with one enrolled host. Production participants are optional.
A rebuilt TEST can replace idle device IDs and remove omitted TEST bindings.
Omitted production bindings remain intact. A changed slot with a live lease
or certification aborts the transaction. Retry after release. Unchanged
active slots keep their reservations. Validation identifies the field or
conflict, and database errors report type and SQLSTATE without credentials.

Each runtime uses only its own plane_devices array and login. Never send the
combined inventory or migration login to a runtime. Installing the inventory
does not enroll hosts, qualify models or enable deployments.

## Login-scoped device discovery

The installer runs `shared-host-capacity-devices.sql` to create
`host_capacity.my_devices()` with execute rights for both runtime roles.
The function derives the caller from session_user. Each role sees only its
own tenant and device UUIDs. Neither needs SELECT on participant.

For automated runtime discovery use `HYPERMESH_SHARED_CAPACITY_SOURCE=database`
and the local Plane role's verify-full DSN. Omit the static device array.
Production uses a private pgpass entry. TEST passes the dedicated Key Vault
value through `HYPERMESH_SHARED_CAPACITY_PASSWORD` in Plane's private environment.
The inventory installer remains the writer. A discovery sweep cannot create
participants or change reservations.

Plane reads participants before serving requests. If the first read fails, participant checks return 503 and the reconciliation loop retries before processing leases. Later read failures preserve the last successful snapshot. A successful empty result clears it.

The participant installer applies `shared-host-capacity-maintenance.sql`
after device discovery. Only the TEST login can request maintenance.
A maintenance row competes for the same unique live slot as both
environments' bookings and certification. Lease and certification cleanup
ignore it. A completed operation cannot reacquire that slot. Reconcile an
interruption with the owner before retrying the signed release for the
same operation. Do not clear another participant's work.

### TEST Halo maintenance visibility

Replay the participant installer with the existing inventory before rolling
out the heartbeat change. It installs `host_capacity.maintenance_clear(uuid,uuid)`
for the TEST login. The result is true only for the caller's participant
when its physical slot has no live maintenance reservation. The query
returns no operation IDs and cannot acquire or release capacity.

Missing discovery, an unavailable function or an active maintenance
reservation defers automatic native planning. Heartbeats continue. The
next heartbeat after release can request certification. The atomic
certification reservation remains mandatory before dispatch.
