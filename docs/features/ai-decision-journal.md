# Platform decision journal

Plane records **accounting metadata only** for ai-service `decision.*` operations
([HM-046](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md)). Prompts,
inputs, and decision results never enter Plane. Metering is separate from
[AIuditor review calibration](ai-review-journal.md).

Design: [ai-service platform inference](https://github.com/hyperme-sh/docs/blob/main/design/ai-service.md)
and tracking issue [ai-service#19](https://github.com/hyperme-sh/ai-service/issues/19).

## Routes

Same `PLANE_AI_TOKEN` bearer and matching `X-Tenant-ID` as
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
| `hourly_internal` | Customer-triggered hourly-only: cost recorded in `plane_ai_decision_usage` for pricing, not `plane_ai_usage` |
| `customer_key` | Customer-owned provider key: recorded in `plane_ai_decision_usage` only |
| (none of the above, not `platform_only`) | Customer token usage: `plane_ai_usage` on `finish` plus non-platform `cost_usd` in usage rows |

Per-attempt rows in `plane_ai_decision_attempts` include `caller`, `decision_class`,
optional `task_id`, model, provider, tokens, and cost.