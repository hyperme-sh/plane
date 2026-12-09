# Brewnix executor bridge v0 (H3 drain)

**Status:** site-token enqueue + poll — Hypermesh / Hyperme.sh  
**Companion:** [sell-pause-v0](sell-pause-v0.md) (job kinds + Host result) · [site-machine-token-v0](site-machine-token-v0.md)  
**Not this PR:** fyber.auditor changes, `privilege_grant`, site mTLS, public-internet network design, GHCR pull / test-plane deploy  
**Live `sell_state` read:** [heartbeat-sell-state-v0](heartbeat-sell-state-v0.md) (`GET /site/devices/{device_id}`)

Hypermesh (also Hyperme.sh). Never bare Hyperme.

Brewnix (site) presents `Authorization: Bearer hm_site_…` and can enqueue `lease_stop` for a box in that site. It can read site-scoped job results. An authenticated host owner or host support operator can enqueue a selling change through `POST /api/v1/hypermesh/jobs`.

**H3 drain sequencing is Brewnix-side, not CP.** The plane enqueues one named job (`lease_stop` with a required `lease_id`, or `sell_pause` with a `device_id`). It does not pick “the” live lease, drain a box, or order pause-then-stop. Brewnix already requires `lease_id` on `hypermesh.lease_stop`.

## Auth

Site machine token. `require_site_machine_token`. Token `site_id` is the **sole scope**. Not `purpose: service`, not `hm_gw_`, not host `device_secret`, not a renter portal API key.

Optional body `site_id` must equal the token site (`require_token_site_id`). Unknown / invalid / expired / revoked → **401**. Cross-site job id or a box bound to another site → **404** (no existence leak).

## Site ↔ device binding

Devices did not carry `site_id`. This PR adds **one optional column** on the existing device row:

| Surface | Field | Rule |
|---------|-------|------|
| `Device.site_id` | optional lowercase identifier | Same shape as the token (`net-tn-cottage`) |
| Operator create | `POST /devices` `{site_id?}` | Bind at intake |
| Operator bind | `PATCH /devices/{id}` `{site_id}` | Bind / unbind an existing box |
| Enqueue scope | `device.site_id == token.site_id` | Unbound or other-site → **404** |

This is not a second membership tree. No site-devices table. `host_org_id` stays the host org. Alembic `0017_device_site_id`.

## Door

Mounted on **hypermesh-service**, forwarded by the control-plane edge at `/api/v1/hypermesh`. Reuses `enqueue_sell_pause` / `enqueue_lease_stop` and `store.jobs` (`hypermesh_jobs`). **No new job kinds.** Not a second bus.

| Method | Path | Auth |
|--------|------|------|
| `POST` | `/api/v1/hypermesh/site/jobs` | site `hm_site_…` |
| `GET` | `/api/v1/hypermesh/site/jobs/{job_id}` | site `hm_site_…` |

Poll `GET` until `status` is `passed` or `failed`. v0 does not long-poll.

Operator `POST /api/v1/hypermesh/jobs` (portal JWT / test) is an additive door: `lease_stop` → `enqueue_lease_stop`, remint `lease_start` → `_enqueue_lease_start` for an existing lease row. It does not replace this site-token path. Site `lease_start` stays **422**. Host pull / result stay `GET /agent/jobs` and `POST /agent/jobs/{id}/result`.

## Fixed bodies

A site token receives HTTP 403 for a selling change on a device in its scope.

```http
POST /api/v1/hypermesh/site/jobs
Authorization: Bearer hm_site_…
{"kind": "lease_stop", "device_id": "<uuid>", "lease_id": "<uuid>"}
```

`lease_id` is **required** for `lease_stop`. Missing or empty → **422**. No omit-for-active. No 409 single-lease fallback. Unknown `lease_id` or a lease on another box → **404**.

`path_b` / `instance_check` / `lease_start` → **422**.

Response (enqueue and poll):

```json
{
  "job_id": "<uuid>",
  "kind": "lease_stop",
  "device_id": "<uuid>",
  "lease_id": "<uuid>",
  "status": "pending",
  "until": null,
  "sell_state": null,
  "passed": null,
  "completed_at": null,
  "created_at": "…"
}
```

`passed` is `null` while `pending`. After Host reports: `true` / `false` from `status`.

## Enqueue ≠ apply

CP writes a `CertJob`. Host pulls it. Host posts the result. `sell_pause` results **require** Host-reported `sell_state` (`selling` | `paused` | `draining` | `off` | `n/a`). `passed=true` with `sell_state=n/a` is rejected on the Host result door. This poll surface copies that Host report; it does not invent `paused`.

No prompt bodies or packet payloads in logs, the event bus, or these JSON bodies.
