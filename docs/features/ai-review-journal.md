# AIuditor review journal

Plane records AIuditor model-review **accounting metadata only** for
[ai-service](https://github.com/hyperme-sh/ai-service) `POST /internal/v1/reviews`.
Prompts, `review_input`, and findings never enter Plane.

Design: [AIuditor content review](https://github.com/hyperme-sh/docs/blob/main/design/aiuditor-content-review.md#ai-service-contract-summary)
and [ai-service platform review API](https://github.com/hyperme-sh/ai-service/blob/main/docs/features/platform-review-api.md).

## Routes

All routes use the same [AI service bearer](ai-persistence.md) and matching `X-Tenant-ID` as
[AI persistence](ai-persistence.md). Platform `decision.*` metering uses a separate
[journal](ai-decision-journal.md) and tables.

### Model rates (read)

`POST /api/v1/hypermesh/internal/ai/{tenant}/model-rates`

Request body: `{ "models": ["<model_id>", ...] }` (1–64 ids). Response:
`{ "models": { "<model_id>": { "input_per_million", "output_per_million",
"complete_flat_usd", "via_default" } } }` with string decimal rates from
`AI_REVIEW_MODEL_COSTS_JSON`. `via_default` is true when the id has no explicit
entry and Plane applied the `default` rate. Unknown ids with no `default` return
`503` / `unavailable` naming the model and `AI_REVIEW_MODEL_COSTS_JSON`. Unset or
invalid configuration uses the same `503` errors as the review journal. This
endpoint is for [ai-service model registry](https://github.com/hyperme-sh/ai-service/issues/23)
selection only; it does not touch review session state.

### Review journal

`POST /api/v1/hypermesh/internal/ai/{tenant}/review-requests/{request_id}`

| Action | Purpose |
| --- | --- |
| `read` | Session row for idempotency (`stage`, `input_fingerprint`, `attempts_started`; final `status`, `usage` when `stage=complete`). `404` / `not_found` when absent or stale-prepared/recovered |
| `prepare` | Bind fingerprint, `review_class`, and subject metadata. `input_conflict` when fingerprint differs |
| `begin_attempt` | `attempt` (1 or 2), `platform_only` (matches ai-service contract). Optional `model`: when set, verifies that model's rate (including via `default`) before accepting; when omitted, verifies only that `AI_REVIEW_MODEL_COSTS_JSON` is set and parses (`503` / `unavailable` when unset, invalid JSON, non-numeric rates, or missing model rate). `attempt_conflict` on duplicate `begin_attempt` |
| `measured` | Persist per-attempt tokens and computed `cost_usd`; resolves model rates from `AI_REVIEW_MODEL_COSTS_JSON` (`503` / `unavailable` when the model has no entry and no `default`); honors `platform_only` |
| `finish` | Complete session; records `plane_ai_review_usage` for `aiuditor.review` non-platform costs (calibration only) |

## Classes and accounting

- `aiuditor.review` — customer review; `usage.cost_usd` on finish is the sum of measured
  attempt costs that are not `platform_only` (failed first attempts are platform-only per
  ai-service policy). Rows in `plane_ai_review_usage` are **internal per-customer metering
  for pricing calibration** (review cost is built into product pricing per
  [AIuditor content review](https://github.com/hyperme-sh/docs/blob/main/design/aiuditor-content-review.md));
  Plane does not post a separate renter ledger debit for these records.
- `aiuditor.internal_evaluation` — platform-paid; all attempts are `platform_only`; finish
  `usage.cost_usd` is zero and no `plane_ai_review_usage` row is written.

Per-attempt rows in `plane_ai_review_attempts` retain full calibration detail (including
platform-only spend).

**`AI_REVIEW_MODEL_COSTS_JSON` is required** before any model attempt: a JSON object mapping
model ids (and optional `default`) to `input_per_million`, `output_per_million`, and optional
`complete_flat_usd`. Plane has no built-in token rates. Explicit zero rates are allowed. Rules-only
`finish` paths (for example funding disabled) do not require the setting because they never call
`begin_attempt`.

Operators may disable customer review funding with `AI_REVIEW_FUNDING_ENABLED=false`
(`review_funding_exhausted` on `prepare` after the session row is persisted so ai-service can
`finish` a rules-only result).

Sessions left in `prepared` or `running` longer than `AI_REVIEW_SESSION_STALE_SECONDS`
(default 900) are dropped on the next locked access so abandoned prepares do not block retries.
Stale recovery on `prepare` rehydrates durable `plane_ai_review_attempts` rows into session
state so recorded attempt numbers stay aligned with metering history.