# Host enrollment and USD lease checkout

A renter creates a lease through the public Plane API with their current scoped
billing principal. Plane stores its lease intent, obtains the USD quote with the
lease id as Idempotency-Key, confirms the contract and commits the pending billing
reference. Only then does it open the configured provider's checkout using the billing
id as Idempotency-Key. The response remains `offered` and includes `checkout_url`
and `payment_status`. A retry reuses the same lease, quote and Checkout session.

The signed payment event only wakes reconciliation. Plane reads authenticated
payment-owner status, amount and currency; its own transaction decides whether to
start the lease and writes the outgoing event. The periodic sweep makes the same
decision when no event arrives. Host tunnel and start acknowledgements still gate
activation. A browser return never opens a lease.

Unpaid USD offers expire after `PAYMENT_LEASE_CHECKOUT_TIMEOUT_SECONDS` (default
1800, range 60–86400) or their contract deadline, whichever comes first. The expiry
is frozen in the creation intent. Closure is durable before refund dispatch; a
late capture remains refundable and cannot start the expired lease. Host failures
use Plane’s recorded failure time and the 30-percent/15-minute refund rule. The provider receives the settlement amounts.

`PAYMENT_LEASE_CURRENCY` defaults to `usd`. Post-v0 USDC requires both explicit
`usdc` currency and `PAYMENT_POST_V0_STABLECOIN_ENABLED=true`; it is not the v0 path.
Shared TEST and physical host validation run only in registered nightly CI, using
Infra's declared fixtures. Package/mock tests do not establish deployed readiness.
