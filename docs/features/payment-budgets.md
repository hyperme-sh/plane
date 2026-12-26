# Payment budgets and lease refunds

Plane owns the [budget API](../../products/hypermesh/docs/payment-budgets.md)
for the [Payment design](https://github.com/hyperme-sh/docs/blob/main/design/payments-connect-fiat.md)
and [HM-041](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md).
The private caller authenticates with the budget credential. No client can
choose a burn amount or budget in the settlement request.

For a committed USDC lease settlement, Plane locks the tenant billing record
before the budget. It reduces the live units to the stored keep amount and
floors the linked allocation at zero. A repeated request returns zero newly
burned atoms. Payment still coordinates payout completion and provider calls.
The ledger operation never credits a wallet.

Account closure counts linked budgets and their allocation operations under
the locked tenant and renter scope. Unlinked budgets prevent a conclusive
empty result. Preserve the old writer until billing and allocation data move
together and closure is verified. See [Payment #290](https://github.com/hyperme-sh/payment-service/issues/290).

Budget creation accepts the verified actor UUID as an optional candidate.
Plane resolves it with the tenant payer lookup and inserts the budget in
one repeatable-read transaction. A subject-only match or missing user leaves
the link empty. Ambiguous attribution returns HTTP 409 before insertion.
The budget credential authorizes this combined operation. Payment need not
perform a separate payer request. Existing ledgers still require coordinated
transfer before changing their writer.

### Budget writer readiness

Payment can check `GET /api/v1/hypermesh/internal/payments/budgets/ready`
over private HTTPS with its budget bearer credential. A writable primary
with budget, allocation, attribution and outbox privileges returns 204
with no response body. Invalid credentials return 403. Unavailable
configuration or persistence returns 503. The check reads no tenant rows
and creates no budget or event. It covers only the budget operations.

## Shared TEST verification

The VPN-scheduled Spanopticon suites use a fixed copy of
`scripts/test_vm_integration.py` installed by Infra on the TEST guest.
Payment checks its authenticated budget writer and the unauthenticated denial.
Plane checks pricing transparency, the web application and catalog, and the
Conductor reservation and receipt validation paths. The read-only accounting
sample reports how many existing attempts it examined. An empty sample cannot
establish that a real lease settled. No new lease or payment is created.
