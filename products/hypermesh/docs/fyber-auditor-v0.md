# fyber.auditor API v0 (Hypermesh / Hyperme.sh)

**Status:** plane door — Hypermesh service module  
**Contract:** [fyber.auditor API v0](https://github.com/Brewnix/inference-iface/blob/main/docs/fyber-auditor-api-v0.md) (frozen)  
**Auth helper:** [site-machine-token-v0](site-machine-token-v0.md) (`require_site_machine_token` / `require_token_site_id`)  
**Companion elevation door:** [privilege-grant-v0](privilege-grant-v0.md) (`fyber.privilege_grant/v0`)  
**Not the auditor ticket:** incident elevation lives on the grant store, not this inbox  
**Live `sell_state` read:** [heartbeat-sell-state-v0](heartbeat-sell-state-v0.md) (`GET /site/devices/{device_id}`) — not a receipt write  

**Jobs door:** [brewnix-executor-bridge-v0](brewnix-executor-bridge-v0.md) (step 3 — not this auditor module)

Hypermesh (also Hyperme.sh). Never bare Hyperme. This is the **API** door, not hyperme.sh the marketing site.

Sites already write a local `fyber.receipt/v0` and POST a typed `notify.operator`. Those POSTs hit this door. The plane is a human inbox + resolution **intent**. Actuation truth stays on the site receipt. UI must not claim a subject is blocked from resolve alone.

## Public path

Mounted on **hypermesh-service**, forwarded by the control-plane edge at:

| Verb | Public path | Who |
|------|-------------|-----|
| `POST` | `/api/v1/auditor/v0/tickets` | site (`hm_site_…`) |
| `GET` | `/api/v1/auditor/v0/tickets/{id}` | site or plane UI |
| `POST` | `/api/v1/auditor/v0/tickets/{id}/resolve` | plane human / timeout worker |
| `POST` | `/api/v1/auditor/v0/tickets/{id}/ack` | site (`hm_site_…`) |

Contract verbs are `/v0/tickets` behind the `/api/v1/auditor` product prefix so they sit on the existing `/api/v1/{product}` gateway table. OpenAPI on hypermesh-service lists these four paths only. No `GET /v0/tickets` collection, no `/route`, no callbacks, no args digests, no prompt/packet bodies.

## Auth

| Call | Credential |
|------|------------|
| create / get (site) / ack | `Authorization: Bearer <spanopticon-machine-site-token>` (`hm_site_…`). Token `site_id` is the sole scope. Body `site_id` must match (`require_token_site_id`). Cross-site `{id}` → **404**. |
| get (plane UI) / resolve | Existing Spanopticon operator write: portal JWT (or `purpose: service` exchange) at the control-plane edge plus `X-Tenant-ID`. Resolve **rejects** a site token. |

Unknown / invalid / expired / revoked site token → reject (no ticket leak). Gateway passes `hm_site_…` through without treating it as a JWT; hypermesh-service verifies the hash.

## Status machine

```
POST /tickets ──► open ──► POST …/resolve ──► resolved ──► POST …/ack ──► acked
```

| `status` | Meaning |
|----------|---------|
| `open` | in inbox; not blocked |
| `resolved` | intent recorded; `site_acked_receipt_id` still `null`; UI is pending-intent (or **timed_out waiting**) — **not** blocked |
| `acked` | site wrote the apply / observe receipt; actuation SoT is that receipt |

Idempotent create upsert key: `(site_id, receipt_id)` when `receipt_id` is set; else `(site_id, trace_id, reason_code)`.

`amended` `patch` allowlist is `ttl_s` only on `firewall.block_ip`. Any other key, or a patch when resolution is not `amended`, is rejected and the ticket stays `open`.

## Redaction

`text_redacted` / `notes_redacted` only. No prompts, packet payloads, secrets, or renter chat in logs, the event bus, or ticket JSON.

Alembic `0016_auditor_tickets` persists `hypermesh_auditor_tickets` with tenant RLS.
