# Host binding owner contract

Hypermesh owns the host_organization_bindings table and this independently
installable package. Auth-service's verified enrollment workflow calls
`lock_identity`, reads `organization_id`, creates the platform organization,
then calls `bind_organization` within the same transaction. The lock keeps the
original host-org-binding-v1 key algorithm, including tenant and immutable
subject, so existing replicas share the same serialization boundary.

The caller supplies a verified immutable identity, retains tenant GUC/RLS
privileges and commits or rolls back the complete enrollment transaction.
The verified caller establishes organization/tenant consistency over the owner HTTP contract.
The binding owner schema enforces unique
bindings. SQL failures propagate; no role grant, commit, cache, service app
import, network request or schema migration is included. Only UUIDs cross the
owner interface. The host-binding-store-v0 contract is 0.1.0, independently of
the six shared inversion libraries and control-plane 0.8.0 wire contract.

Only Hypermesh's authenticated HTTP owner calls this persistence package.
Auth-service neither imports it nor queries the binding table. The HTTP call
commits a replay-safe organization reservation; that metadata grants no host
permission. Auth-service separately commits role/membership grants atomically
under the existing advisory key, after the owner request completes. Failed or
lost owner replies fail the grant; retries recover the same reservation.
