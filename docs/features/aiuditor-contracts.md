# AIuditor native lease contracts

[Accounting isolation](https://github.com/hyperme-sh/docs/blob/main/design/accounting-isolation.md)
defines the internal backend. Configure the
[Plane service](../../products/hypermesh/README.md#aiuditor-native-lease-contracts)
with `AIUDITOR_CONTRACT_BACKEND=internal`, the operator's
`AIUDITOR_SERVICE_URL`, and a dedicated `AIUDITOR_INTERNAL_TOKEN`.
Use `AIUDITOR_REQUIRED_WRITER=private` for the operator role.

Plane checks the writer at `/api/v1/aiuditor/meta` before requesting
`POST /api/v1/aiuditor/contracts/fulfill` with the lease ID as idempotency
key and the tenant as scope. The signed response must identify the same
tenant, lease, requested contract (when supplied), parties and meters.
The signed interval must cover the reservation within the client's clock
tolerance. Only `accounting_backend=internal` with an absent or null
`rail` is accepted. A mismatch fails checkout with HTTP 503.

Keep `AIUDITOR_CONTRACT_RAIL` and `AIUDITOR_PAID_CHECKOUT_TOKEN` unset in
internal mode. Mixing those settings disables checkout. Provider-specific
deployments leave `AIUDITOR_CONTRACT_BACKEND` unset and retain their rail
and payment authority. A native lease contract does not confirm payment.
