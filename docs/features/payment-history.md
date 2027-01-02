# Customer billing history (HM-041)

[Plane #28](https://github.com/hyperme-sh/plane/issues/28) provides the read side
for [Payment #290](https://github.com/hyperme-sh/payment-service/issues/290).
Payment posts the authenticated subject to
`/api/v1/hypermesh/internal/payments/{tenant}/history` over HTTPS with a distinct
`PLANE_PAYMENT_HISTORY_TOKEN` bearer. The JSON body accepts subject, limit
(1–500, default 50) and offset (default 0). For detail supply only subject
and the billing_id UUID query parameter. The operation never writes data.

Count and page use the same read-only snapshot, tenant and exact actor subject.
The response echoes tenant_id and subject with total and items. A missing or
foreign detail returns an empty page. Rows include id, scope, status, amount,
currency, payment_type, created_at, a stablecoin flag and optional original tax
capture facts. Provider identifiers and raw metadata stay in Plane.
Missing configuration or unavailable storage returns 503. No legacy data
is imported and no billing writer is switched by this change.

See [customer billing history in the shared payments guide](https://github.com/hyperme-sh/docs/blob/main/public-bundle/payments.md#customer-billing-history).

## Internal usage

Payment sends `POST /api/v1/hypermesh/internal/payments/{tenant}/usage` with
a dedicated `PLANE_PAYMENT_USAGE_TOKEN` bearer over HTTPS. The body contains
the authenticated subject, commitment_billing_record_id and positive integer
quantity up to one billion. An identifier (1–255 characters) and listing_id
UUID are optional. Plane returns 200 with the submitted fields, tenant_id,
billing_record_id and status recorded. The operation never invokes Stripe.

The tenant and customer must own the commitment. A missing or foreign parent
or a record outside the commitment scope returns 404. A settled or unsuccessful commitment returns 400. Plane locks
the commitment and uses a unique tenant and usage identifier index in the same transaction. Migration 0076 preserves unkeyed writes and stops on pre-existing duplicate keys without deleting ledger data.
Identical retries against a valid commitment return the original row. Changed
inputs conflict (409). Without an identifier, each request creates a row.

The TEST fixture catalog declares a
single zero-value commitment for the primary payer. The existing TEST-only
marketplace setup prepares it without editing conflicting records or restoring
retired identities. No provider, wallet or payment event is involved.

## Lease payment evidence

Payment posts a lease_id UUID to /api/v1/hypermesh/internal/payments/{tenant}/lease
with a distinct PLANE_PAYMENT_LEASE_TOKEN bearer. Plane reads billing records
and allocations in one read-only snapshot. The response echoes the tenant
and lease with a payment projection or null. A lease can match through
its allocation, direct lease ID, deposit metadata or USDC request ID.
Matching several fields on one record counts once. Multiple matching
billing records or conflicting bindings
return 409. No provider payload, wallet or raw billing metadata is returned.

## Invoice entitlement

Payment posts billing_id to /api/v1/hypermesh/internal/payments/{tenant}/invoice
with the dedicated PLANE_PAYMENT_INVOICE_TOKEN bearer. The reply echoes the
tenant and billing UUIDs. A missing or foreign record yields null entitlement.
Only a succeeded stripe_invoice in invoice scope is eligible. Other records
return eligible false with no user ID. After a refund commits,
the next read of the same invoice returns eligible false and omits the
previous user identity. Responses including misses carry Cache-Control
no-store. This read never grants access itself.

## Payment obligations

Payment posts an empty JSON object to /api/v1/hypermesh/internal/payments/{tenant}/obligations
with a dedicated PLANE_PAYMENT_OBLIGATIONS_TOKEN bearer. Plane returns the tenant ID
and allocated obligations ordered by observation time and lease ID from one
read-only snapshot. Missing or inconsistent billing evidence fails the read.
Transfer identifiers and raw metadata stay in Plane. No payout is executed.

## Private bank journal

Payment posts billing_id to /api/v1/hypermesh/internal/payments/{tenant}/bank-journal
with PLANE_PAYMENT_BANK_JOURNAL_TOKEN. Plane returns only the tenant and billing
UUIDs and the retained stripe_bank_payout object. A foreign, missing or non-lease
record returns a null journal. A present plan must match both IDs and explicitly
declare livemode false. Conflicts return 409. This read never calls a provider.

## Private refund journal

Payment posts billing_id to /api/v1/hypermesh/internal/payments/{tenant}/refund-journal
with PLANE_PAYMENT_REFUND_JOURNAL_TOKEN. A single read returns status, pending
refund, late correction and transfer evidence. Missing, foreign or non-lease
records and absent refund journals yield a scoped null. Inconsistent tenant or
billing bindings return 409. The operation does not issue refunds.

## Transfer journal

POST /api/v1/hypermesh/internal/payments/{tenant}/transfer-journal accepts a billing_id
with PLANE_PAYMENT_TRANSFER_JOURNAL_TOKEN. It reads only stripe_connect_transfer
from a matching lease. A missing object returns a scoped null journal. Conflicting
transfer or prepared-state identities return 409. This operation cannot send
transfers, update attempts or return the rest of the billing metadata.
A missing or blank transfer credential returns 503 naming the setting.
Reused credentials return 503 naming both settings without their values.

## Deposit capture journal

POST /api/v1/hypermesh/internal/payments/{tenant}/capture-journal accepts
billing_id using PLANE_PAYMENT_CAPTURE_JOURNAL_TOKEN. A single read-only
query joins the lease deposit to its tenant-scoped order and bound tax
calculation. Missing deposits return a scoped null. Mismatched identities,
checkout records and inconsistent frozen tax return 409. The payment rail selects the stored processor_reference, which must match the deposit. Payment validates
the original settlement before returning a snapshot. No tax address, unrelated
journal, or full billing record leaves Plane.

## Host payouts

POST /api/v1/hypermesh/internal/payments/{tenant}/payouts requires
PLANE_PAYMENT_PAYOUTS_TOKEN. Payment supplies the host_org_id from the
current host-management decision. Plane filters by tenant and organization
before applying limit (1 to 500, default 100) and offset in billing ID order.
The response echoes the scope and pagination and includes payout summaries
only. Dispatch plans, account details and unrelated metadata stay private.
Contradictory stored identities return 409. The operation cannot send funds.

## Settled card counts

Migration 0089 stores anonymous per-second totals by provider platform and mode.
The 90-day fee window includes the boundary. Unknown issuer countries are skipped.
The settlement transaction must count only the first successful capture, so a
rollback also cancels the increment. No reader or writer switches in this migration.

## USD lease status

Payment posts billing_record_id, organization_id, user_id and subject to
/api/v1/hypermesh/internal/payments/{tenant}/usd-status with PLANE_PAYMENT_USD_STATUS_TOKEN.
The read-only snapshot echoes those identities and tenant_id. A null payment
means the record is missing or outside the USD lease scope. Principal mismatch
returns 403 and inconsistent frozen bindings return 409. The attempt must
carry a valid payment intent ID if present and match any intent ID already
recorded on the bill. A conflict returns 409 without exposing either value.
Only status, IDs and cent amounts leave Plane. Migration 0079 provisions tenant-bound card attempts.
It does not import legacy Payment data, open cards or contact a provider.

### USD and USDC obligations

Migration 0080 retains existing rows as USDC. USD allocations and obligations
carry net cents with null wallet and token amounts. A USD refund also has no
original token amount. Payment can request include_payout_rail=true for an
explicit usd or usdc value per item. The default response stays unchanged.
A refunded obligation has zero net value and must match a retained refund,
its original allocation and a refunded zero-amount bill. Conflicting or
missing bindings fail the whole read. No money moves during this lookup.

### Filter obligations by payout method

Payment can send `payout_rail` set to `usd` or `usdc` on its internal obligations
request. Plane filters by tenant and payout method in the same query and
returns both values even for an empty list. The existing `include_payout_rail`
option still controls the field on individual items. Omitting the filter
preserves the combined response. If the obligation, allocation or retained
refund disagree on the payout method, either affected filter returns 409.
A caller can distinguish this conflict from an empty list.

TEST marketplace startup prepares the usage commitment alongside one zero-value USD and one USDC obligation for the primary payer. Repeated prep checks both records and stops on a conflict. Neither record creates a transfer or a usable wallet.

## USD card success outbox

The internal settlement helper stages payment.succeeded.v3 using the locked
lease subtotal, payer and intent. It preserves Payment’s event ID and billing
correlation. An identical retry reuses the staged event. Conflicting facts abort
the transaction. The internal settle_card operation commits the bill, verified
mode, anonymous count, outbox and delivery receipt together. Only the first
on-time capture increments the count. Late or disputed captures still need
Payment’s refund path. Payment remains the active writer until cutover.

## USD event replay

Migration 0087 reserves one event ID per tenant in payment_usd_events.
Each row links a payload digest to a billing record in the same tenant.
A future settlement or invoice operation must insert this row in the same
transaction as the billing change. There is no standalone event write API.
Payment still owns the active transaction until those writes and existing
records move together. This migration neither imports events nor changes
the status reader.

Plane's internal apply_event runs the billing change on the same connection
as the receipt. A matching replay returns the original bill without repeating
the change. A changed digest or card billing ID returns 409. Invoice changes
may resolve the bill inside the transaction. The callback must use only the
supplied connection and must never commit or contact a provider.

## Card intent binding

After provider validation, bind_intent locks the tenant and billing attempt
and compares the frozen quote with the snapshot from before the call. A
concurrent identical binding is a no-op. A changed attempt or a different
intent conflicts. The caller owns billing authorization, tenant scope and
commit. This internal helper exposes no endpoint and does not move live writes.

Before binding an intent, the authorized billing transaction can use
freeze_tax to save a validated provider calculation on the unchanged
attempt. It must already have checked the pending quote and expiry.
An identical retry returns the current attempt including any intent
created in the meantime. A different calculation or changed inputs return
409. The caller owns commit and rollback.

## Starting a USD card attempt

After owner authorization, begin_attempt locks the tenant billing record,
checks the pending quote and freezes the fee inputs and Connect transfer
setting together. Retries keep the first snapshot. The caller owns commit
and rollback. This helper does not expose a new route or move live writes.
The frozen fee policy includes the original subtotal. A repriced bill requires a new attempt even when the updated quote matches the bill.

Before capture, the internal billing operation locks the quote and attempt
again and checks the principal, frozen subtotal, refund state and expiry.
The caller releases the transaction before the provider request. A confirmed
cancellation rechecks the same binding and fails only a pending bill.
These helpers do not expose a route or move the active writer.

## Isolated TEST USD checkout

The normal Plane command uses the configured Payment service for paid
leases when `ACCOUNTING_BACKEND=none`. This leaves lease accounting unset
so the offer can include its USD amount and PaymentIntent status. Configure
`PAYMENT_LEASE_CURRENCY=usd` and the isolated Payment service URL. Confirm
Stripe test mode on Payment before starting the journey.

Use a separate TEST stack with its own database, service network and Edge
routes. Existing reservations need their original accounting backend.
Shared TEST keeps internal accounting, which remains the default. HTTP
accounting continues to use its configured service. See the
[USD payment design](https://github.com/hyperme-sh/docs/blob/main/design/payments-connect-fiat.md).

## Verified Stripe mode

Migration 0092 leaves existing bills with unknown Stripe mode. The internal
capture helper checks the verified charge mode and intent against the locked
attempt before setting stripe_livemode on the settlement connection. The
database rejects changes or clearing once recorded. No metadata backfill,
new HTTP route, erasure permission or live writer switch is included.
