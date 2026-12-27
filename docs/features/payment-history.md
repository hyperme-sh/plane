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
