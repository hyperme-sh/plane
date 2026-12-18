# Payment budget operations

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
on its current ledger until refund burns and account closure use Plane too.
