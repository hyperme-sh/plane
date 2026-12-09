# Public pricing transparency (WP-PAN-15)

`GET /api/v1/hypermesh/pricing/transparency` is public through the control-plane
edge and directly on hypermesh-service. The exact GET path is allowlisted;
adjacent paths and writes remain authenticated.

The response has two fields:

- `ruleset`: `version`, `active: true`, and `public_summary` from
  hypermesh-pricing's `GET /v1/rulesets/active`.
- `pools`: public marketplace pool IDs with `at_floor`, `at_cap`,
  `boost_active`, `degraded`, `round_start`, and `ruleset_version`.

Only marketplace classes with `public_sku=true` appear. Tenant headers and
credentials cannot select another tenant for this endpoint, including its RLS
binding. Host identities, orders, costs, seeds, alerts, engine parameters, and
upstream error bodies are never projected into the response.

Pool flags come from persisted state, so writes from another plane replica are
visible. The newest completed realtime round is selected for each pool;
day-ahead and future rounds do not replace it. A degraded round remains
visible. An open pool pricing alert sets `degraded=true` even if the last stored
quote was healthy. Other flags still describe that last round. Pools without a
completed round have null flags, version, and time (an open alert may still set
degraded to true). An empty marketplace returns `pools: []`.

Active engine rules can differ from the rules on an older pool round. Both
versions are reported separately. Round timestamps let consumers identify
older observations; these are transparency metadata, not checkout quotes or a
guarantee that supply is available. This endpoint does not change hourly or token
pricing. The throughput-map version will be added with WP-PAN-09.

The engine URL comes from `HYPERMESH_PRICING_URL`. The public engine GET needs
no `PRICING_SERVICE_TOKEN`, does not forward caller headers, does not follow
redirects, has a two-second total budget, and does not retry. Missing URL,
invalid/non-active rules, upstream failure, or invalid pool data returns 503
with the generic detail `Pricing transparency unavailable`. Responses stay
`private, no-store`; no stale active-rules card is served across a rules change.

Validation lives in `tests/test_pricing_transparency.py` and the edge public
browse tests. Fixtures labeled EXAMPLE are synthetic and are not measured
pricing or throughput claims.
