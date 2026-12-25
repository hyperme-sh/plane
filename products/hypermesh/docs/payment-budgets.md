# Payment budget operations

See the [feature contract](../../../docs/features/payment-budgets.md) for closure and rollout scope.

Use the dedicated PLANE_PAYMENT_BUDGET_TOKEN bearer over private HTTPS.
The prefix is /api/v1/hypermesh/internal/payments/{tenant}/budgets.

- GET lists budgets with limit (1–500) and offset. GET /{budget} reads one.
- POST creates a budget from owner_pubkey, mint_pubkey, ceiling_lamports,
  optional label and optional user_id. Only a matching tenant user is linked.
  Creation generates an ID. Do not repeat a creation after an ambiguous response.
- POST /{budget}/allocate accepts operation_id and positive delta_lamports.
  Reuse the same operation ID and delta after uncertain delivery. A replay
  returns the original post-allocation balance even after a later burn.
  Changed deltas and insufficient headroom return 409. Missing budgets return 404.

The transaction locks the tenant budget and writes the balance, operation and
Payment event together. Configure PAYMENT_EVENTS_PRODUCER_TOKEN for delivery
to HYPERMESH_EVENTS_INGEST_URL. Without it events remain queued. Keep Payment
on its current ledger until the transfer described below.

POST /settlements/{billing}/burn under the budget prefix takes no body.
The tenant-scoped USDC lease billing record must already hold a committed
settlement plan. Plane locks it before locking the linked budget, derives
the burn from the stored keep amount and records ledger completion in the
same transaction. Replays return zero newly burned atoms. No wallet credit
or provider call occurs. A missing explicit budget, wrong owner or ambiguous
legacy fallback stops the operation.

Plane closure discovery counts linked budgets and operation rows in the
tenant renter scope. Unattributed budgets keep inherited discovery unresolved.
Keep the current Payment writer until the billing and payout records are
transferred and the closure path is qualified together.
