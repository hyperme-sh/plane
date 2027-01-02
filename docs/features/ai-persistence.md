# AI service persistence

Plane exposes the typed contract in FastAPI OpenAPI under
`/api/v1/hypermesh/internal/ai/{tenant}`. A single matching X-Tenant-ID
and the environment-specific AI bearer authorize AI reads, accounting requests, the
[AIuditor review journal](ai-review-journal.md), and the
[platform decision journal](ai-decision-journal.md).
In TEST (`HYPERMESH_DEPLOYMENT_TIER=test`), only a Keycloak service token
from `svc-ai-service` with audience `plane` and scope `plane.ai` is accepted.
Set `KEYCLOAK_ISSUER` and its matching `KEYCLOAK_JWKS_URL`. A leftover
`PLANE_AI_TOKEN` is ignored. Other environments retain their current bearer.
Coordinate the TEST rollout with ai-service and reconciler delivery under
[Infra #5697](https://github.com/FyberLabs/infra/issues/5697).
Only the separate PLANE_AI_PURCHASE_TOKEN bearer can PUT a purchase entitlement
with its buyer, listing, purchase and license hash. Plane checks the agent listing.

The accounting-requests path uses the actor and original request UUID. Prepare
binds model, prompt fingerprint and limits. Only one claim may start inference.
An unknown provider outcome remains running. Measurement records actual counts.
Finish uses idempotent quota mutations and atomically commits the final journal,
budget audit, successful inference and tokens.used.v1 outbox entry. Usage reads
and audit are tenant scoped. The inference UUID identifies the audit entry.
The Plane HTTP relay uses HYPERMESH_EVENTS_INGEST_URL and AI_EVENTS_PRODUCER_TOKEN
to send the ai-service envelope to Events. A delivery failure rolls back the
acknowledgement. The next relay pass uses the same event UUID.

Configure AI_ACCOUNTING_MODEL_INPUT_LIMITS_JSON and, for HTTP funding,
AI_ACCOUNTING_BACKEND and AI_ACCOUNTING_MODEL_RESOURCES_JSON on Plane.
The internal backend uses Plane's provisioned accounting_scope_state ledger.

For internal funding, the existing operator grant endpoint accepts the
`tokens` unit for a user or organization. It shares the accounting ledger
with AI. The audit binds the grant key to the unit as well as amount and scope.
Token grants cannot fund milliseconds. AI itself cannot grant quota.

[Startup consumers](https://github.com/hyperme-sh/docs/blob/main/architecture/startup-consumers.md) · [AI service](https://github.com/hyperme-sh/ai-service/pull/14)

## HTTP intake for TEST

POST /events uses separate PLANE_AI_EVENTS_TOKEN and PLANE_TURN_EVENTS_TOKEN
producer credentials and the registered event schema. Plane records the envelope
under the events-http consumer in its tenant-scoped inbox before acknowledging.
Repeated delivery returns the original event UUID. A changed envelope or tenant
on the same UUID conflicts. This receipt is independent of downstream processing.
In TEST the AI outbox targets AI_EVENTS_INGEST_URL on loopback and TURN sends
redacted allocation events to Plane's internal HTTP address.
