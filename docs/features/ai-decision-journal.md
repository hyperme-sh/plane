# Platform decision journal

Plane records **accounting metadata only** for ai-service `decision.*` operations
([HM-046](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md)). Prompts,
inputs, and decision results never enter Plane. Metering is separate from
[AIuditor review calibration](ai-review-journal.md).

Design: [ai-service platform inference](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md)
and tracking issue [ai-service#19](https://github.com/hyperme-sh/ai-service/issues/19).

## Routes

Same [AI service bearer](ai-persistence.md) and matching `X-Tenant-ID` as
[AI persistence](ai-persistence.md).

`POST /api/v1/hypermesh/internal/ai/{tenant}/decision-requests/{request_id}`

| Action | Purpose |
| --- | --- |
| `read` | Session row for idempotency (`caller`, `decision_class`, `stage`, `input_fingerprint`, `attempts_started`; final `status`, `usage` when `stage=complete`) |
| `prepare` | Bind `caller`, `decision_class`, fingerprint, and subject metadata (including optional `task_id`). `input_conflict` when fingerprint differs |
| `begin_attempt` | `attempt` (1 or 2), metering hints (`platform_only`, `hourly_internal`, `customer_key`), optional `model` for pre-call rate verification |
| `measured` | Persist per-attempt tokens and computed `cost_usd`; ai-service supplies metering hints derived from caller and linked customer task |
| `finish` | Complete session; write `plane_ai_decision_usage` and, for customer token billing, `plane_ai_usage` |

Every action includes `caller` (authenticated service identity) and `decision_class`.
Idempotency is scoped to tenant, `caller`, `decision_class`, and `request_id`.

Model rates use the same `AI_REVIEW_MODEL_COSTS_JSON` and `POST …/model-rates` route as the
[review journal](ai-review-journal.md).

## Classes

The journal accepts decision.model_review and decision.model_selection for
Conductor and decision.pricing_advice for Pricing. ai-service authenticates
callers and checks class assignments. Placement remains disabled pending HM-022.

## Metering

ai-service derives metering from the authenticated caller and linked customer task;
callers do not supply a payer.

| Hint | Meaning |
| --- | --- |
| `platform_only` | Platform cost (background or failed first attempt) |
| `hourly_internal` | Customer-triggered hourly-only: pricing uses the matching `plane_ai_decision_attempts` rows, not `plane_ai_usage` |
| `customer_key` | Customer-owned provider key: recorded in `plane_ai_decision_usage` only |
| (none of the above, not `platform_only`) | Customer token usage: `plane_ai_usage` on `finish` plus non-platform `cost_usd` in usage rows |

Per-attempt rows in `plane_ai_decision_attempts` include `caller`, `decision_class`,
optional `task_id`, model, provider, tokens, and cost.

Each flag on a new `plane_ai_decision_usage` summary means at least one
measured attempt used that mode. Flags can overlap across attempts. Older
summaries used `platform_only` only when all attempts were platform-funded.
The summary cost combines all non-platform attempts.

For hourly pricing, `PostgresDecisionJournal.hourly_cost_usd` sums only
`plane_ai_decision_attempts` rows with `hourly_internal IS TRUE` for the
tenant, caller, class and request. It returns zero when none match. For
example, a $0.30 customer-key attempt followed by a $0.10 hourly attempt
contributes $0.10 to hourly pricing even though the summary cost is $0.40.

## Issuer task binding

Migration 0085 adds tenant-scoped decision tasks. The trusted task issuer
writes a binding before handing a task UUID to a caller. It uses
`PUT /api/v1/hypermesh/internal/ai/{tenant}/decision-tasks/{task_id}` with
matching X-Tenant-ID and a dedicated PLANE_AI_TASK_ISSUER_TOKEN bearer.
Configure this role only on Plane and the trusted issuer. The issuer derives
the following fields from its authoritative task and customer settings.

| Field | Value |
| --- | --- |
| caller | conductor or pricing |
| billing | platform, token, hourly or customer_key |
| user_id, organization_id | UUIDs or null. Customer billing requires a user |
| allowed_models, capable_models | Model lists. Null means unrestricted and an empty list permits none |
| performance_pin | Selector model or null |
| expires_at | Timestamp with time zone |

An identical PUT is idempotent. A conflicting PUT returns 409, including
after expiry. Issue a fresh UUID for changed terms. No prompt or result is stored.

The [ai-service decision API](https://github.com/hyperme-sh/ai-service/blob/main/docs/features/platform-decision-api.md)
uses the [AI service bearer](ai-persistence.md) to POST only the caller to the same path. It receives the
binding without caller or expiry. Unknown, expired or differently scoped
tasks return 404. The journal checks the task again at preparation and
admission, takes the user and organization from the binding and checks
metering against that billing mode. A failed first attempt is platform cost.
Already admitted work can still report usage after expiry. Background work
without a linked task continues to use the existing journal.
