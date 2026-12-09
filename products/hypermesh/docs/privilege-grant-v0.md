# fyber.privilege_grant API v0 (Hypermesh / Hyperme.sh)

**Status:** plane store — Hypermesh service module  
**Contract:** [fyber.privilege_grant v0](https://github.com/Brewnix/inference-iface/blob/3621849bbf7c368b1d709356c465883144300208/docs/privilege-grant-v0.md) (frozen 2026-09-07 at commit `3621849bbf7c368b1d709356c465883144300208`)  
**Auth helper:** [site-machine-token-v0](site-machine-token-v0.md) (`require_site_machine_token` / `require_token_site_id`)  
**Companion:** [fyber-auditor-v0](fyber-auditor-v0.md) (one-shot held-tool ticket). A ticket may mint a grant. A grant is not a ticket.  
**Not this PR:** SociACL Check UX, auto-defense UI, `schemas/` amend, incident store / join, NSG / network, GHCR pull, marketing site, plane sync of already-minted **home** grants  

Hypermesh (also Hyperme.sh). Never bare Hyperme. This is the **API** door, not hyperme.sh the marketing site.

Automations **propose**. A human (or dual-control) **mints** on the plane. The site hot-reloads allowlists / budgets / `rails_profile` for one `(site_id, incident_id)` until `active_until`. After mint, `active_until` is source of truth if the plane drops. The LLM never executes and is never `resolved_by`. Empty `asks` are refused — use a ticket.

## Public path

Mounted on **hypermesh-service**, forwarded by the control-plane edge at:

| Verb | Public path | Who |
|------|-------------|-----|
| `POST` | `/api/v1/grants/v0/grants` | site (`hm_site_…`) propose |
| `GET` | `/api/v1/grants/v0/grants/{grant_id}` | site (same site) or plane operator — **includes** expired / revoked / denied / timed_out (audit; not 404) |
| `GET` | `/api/v1/grants/v0/grants?status=proposed\|approved` | site only — narrow list; optional `incident_id` for one-case sync / hot-reload |
| `POST` | `/api/v1/grants/v0/grants/{grant_id}/resolve` | plane operator / dual-control — **not** site minting elevation |
| `POST` | `/api/v1/grants/v0/grants/{grant_id}/revoke` | plane operator |
| worker | expire approved past `active_until` → `expired` | lazy on read / list (`spanopticon:expiry`). `timed_out` is a plane resolve outcome. |

No `ack`. No `/sync` door for already-minted home grants. Contract verbs are `/v0/grants` behind `/api/v1/grants`. Docs-first — **no** `schemas/privilege_grant` file.

## Auth

| Call | Credential |
|------|------------|
| propose / get (site) / list | `Authorization: Bearer <spanopticon-machine-site-token>` (`hm_site_…`). Token `site_id` is the sole scope. Body `site_id` must match (`require_token_site_id`). Cross-site `{grant_id}` → **404**. |
| get (plane UI) / resolve / revoke | Portal JWT (or `purpose: service` exchange) at the control-plane edge plus `X-Tenant-ID`. Resolve and revoke **reject** a site token. |

Unknown / invalid / expired / revoked site token → reject (no grant leak). Gateway passes `hm_site_…` through without treating it as a JWT.

## Propose idempotency

Replay returns the stored grant (`200`, same `grant_id`). No second row.

| Key | When |
|-----|------|
| `(site_id, incident_id, trace_id)` | Default. Same envelope cycle proposing again. |
| `Idempotency-Key` header (1–128) | Optional override, scoped to the token site. Replay of that header returns the same grant. |

`parent_grant_id` supersedes a prior grant and needs a **new** `trace_id` (or a new `Idempotency-Key`). This is not an auditor receipt upsert.

## Home offline mint

Home may mint `break_glass` locally when the plane is down (owner approve + local grant JSON + receipt). That mint **stays site-local**. The site must **not** `POST …/resolve`. This PR does **not** add a plane sync door for already-minted home grants. When the plane is up, the site proposes; a plane operator resolves.

## Status machine

```
POST /grants ──► proposed ──► POST …/resolve ──► approved ──► expire / revoke ──► expired / revoked
                      │
                      ├─ denied
                      └─ timed_out (plane resolve)
```

`GET /grants/{grant_id}` returns the row in any terminal status for audit. The narrow list is `proposed|approved` only.

`incident_id` is required. `asks` must be non-empty (five kinds only). Unknown / CUT kinds (`mcp_allowlist`, `shell_unrestricted`, `rails_profile` as an ask, …) are refused and not stored. `budget_tokens` requires a sibling `model_tier`. Asks outside the profile max (including `hypermesh.*` on `ir_elevated` defaults) are refused. `blast_radius` is `site`. Extra keys fail validation.

## Resolve (plane only)

- Approve may amend asks **down** only (drop asks / shrink tools / lower limits). Never expand.
- `break_glass` TTL clamped to ≤ **3600** (prefer **1800**).
- `break_glass` approve requires `notes_redacted` and `ticket_id` pointing at an auditor ticket with `reason_code: break_glass` (same site).
- LLM is never `resolved_by`.

## Ladder

| Profile | Max catalog | Max TTL |
|---------|-------------|---------|
| `strict` / `null` | no elevated grant (`strict` refused; `null` = baseline `notify.operator` deltas only) | — |
| `ir_elevated` | `health.restart_service`, `notify.operator`, optional `ids.suricata_pass`; `rate_limit_raise`; `budget_tokens` + `model_tier` ∈ `{local_small, local_large}`; IR `prompt_route`. **`hypermesh.*` is not in this catalog.** | ≤ 8h |
| `break_glass` | all of `ir_elevated` + `plane_ir` / `host_leased` + emergency templates + `packs/emergency-v0` (ships **empty**; still does not imply `hypermesh.*`) | ≤ 60m, prefer 30m |

Alembic `0019_privilege_grants` persists `hypermesh_privilege_grants` with tenant RLS and a unique `(tenant_id, site_id, incident_id, trace_id)`.
