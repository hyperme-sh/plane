# Heartbeat `sell_state` read (step 4)

**Status:** site-token live posture — Hypermesh / Hyperme.sh  
**Companion:** [sell-pause-v0](sell-pause-v0.md) · [brewnix-executor-bridge-v0](brewnix-executor-bridge-v0.md) · [Brewnix preempt v0](https://github.com/Brewnix/inference-iface/blob/main/docs/hypermesh-preempt-v0.md)  
**Out of scope:** auditor, site jobs enqueue, `privilege_grant`, site mTLS, public-internet network design, GHCR pull / test-plane deploy

Hypermesh (also Hyperme.sh). Never bare Hyperme.

Host already reports `sell_state` on `POST /agent/heartbeat` (host#6) and on `sell_pause` results (spanopticon#37). CP persists that value on the device. Operators already read it on `GET /devices?view=portal` (`HostStatus`). This door is the **Brewnix** read of the same last Host report.

Do **not** conflate this with site `fyber.receipt/v0`. Actuation SoT stays on the site receipt. Auditor tickets are intent only. This GET is last-known Host posture on CP, not a receipt write.

## Why heartbeat is the live source

| Cycle | What carries `sell_state` |
|-------|---------------------------|
| `sell_pause` job | Result `{passed, sell_state, until?, device_id?}` is SoT for **that cycle**. Also writes `Device.sell_state`. |
| `lease_stop` job | Result stays `{passed, image_hash?}`. **No** `sell_state`. Copy last heartbeat / last-known. |
| After `until` expiry | Host returns to `selling` on the **next heartbeat**. The old `sell_pause` result stays `paused`. |
| H3 deferred / stop-only | Brewnix needs last heartbeat / last-known ∈ `{paused, off, n/a}` before automated `lease_stop`. |

`sell_state` enum stays `selling` \| `paused` \| `draining` \| `off` \| `n/a`. `path_b` jobs are not reused for other purposes, and `path_b_state` is never copied into `sell_state`.

## Door

Mounted on **hypermesh-service**, forwarded by the control-plane edge at `/api/v1/hypermesh`. Site machine token. `require_site_machine_token`. Token `site_id` is the **sole scope**. `device.site_id` must equal the token site. Unbound / other-site → **404**.

| Method | Path | Auth |
|--------|------|------|
| `GET` | `/api/v1/hypermesh/site/devices/{device_id}` | site `hm_site_…` |

```json
{
  "device_id": "<uuid>",
  "site_id": "net-tn-cottage",
  "sell_state": "paused",
  "last_heartbeat_at": "…"
}
```

`sell_state` is last Host-reported (heartbeat or `sell_pause` result). Omit on heartbeat leaves last known. Default `n/a` until Host reports one.

No prompt bodies or packet payloads in logs, the event bus, or this JSON.
