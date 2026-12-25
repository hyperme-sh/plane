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
