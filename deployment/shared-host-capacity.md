# Plane capacity participants

The Plane capacity migration login owns the host_capacity schema in the separate
host_capacity database. On an empty database, install shared-host-capacity.sql
and then shared-host-capacity-certification.sql as plane_capacity_migration.
The two scripts are initialization migrations. Do not replay them over existing
reservations. Infrastructure owns database creation and login provisioning.

The participant installer reads the private JSON output of the Infra fleet
generator with --capacity-bindings on stdin. Use the migration login's private
libpq password file. The installer uses verified TLS. It installs the five
physical slots in one transaction and grants each Plane only its participant
functions. Native certification is available to the TEST participant.
Replaying the identical mapping preserves all reservations. Changed mappings
need reconciliation with the owning Planes before any reassignment.

Each runtime uses only its own plane_devices array and login. Never send the
combined inventory or migration login to a runtime. Installing the inventory
does not enroll hosts, qualify models or enable deployments.
