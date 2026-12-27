# AI service persistence

Plane exposes the typed contract in FastAPI OpenAPI under
`/api/v1/hypermesh/internal/ai/{tenant}`. A single matching X-Tenant-ID
and PLANE_AI_TOKEN bearer authorize AI reads, requests and delivery acknowledgements.
Only the separate PLANE_AI_PURCHASE_TOKEN bearer can PUT a purchase entitlement
with its buyer, listing, purchase and license hash. Plane checks the agent listing.

The accounting-requests path uses the actor and original request UUID. Prepare
binds model, prompt fingerprint and limits. Only one claim may start inference.
An unknown provider outcome remains running. Measurement records actual counts.
Finish uses idempotent quota mutations and atomically commits the final journal,
budget audit, successful inference and tokens.used.v1 outbox entry. Usage reads
and audit are tenant scoped. The inference UUID identifies the audit entry.
AI delivers the stored envelope to Events and acknowledges its event UUID.
A retry recovers the same delivery without repeating inference.

Configure AI_ACCOUNTING_MODEL_INPUT_LIMITS_JSON and, for HTTP funding,
AI_ACCOUNTING_BACKEND and AI_ACCOUNTING_MODEL_RESOURCES_JSON on Plane.
The internal backend uses Plane's provisioned accounting_scope_state ledger.

For internal funding, the existing operator grant endpoint accepts the
`tokens` unit for a user or organization. It shares the accounting ledger
with AI. The audit binds the grant key to the unit as well as amount and scope.
Token grants cannot fund milliseconds. AI itself cannot grant quota.
