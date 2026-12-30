# Hypermesh `sell_pause` job + result schema (H2)

**Status:** schema decided — CP types / OpenAPI / enqueue channel  
**Companion:** [Brewnix preempt v0](https://github.com/Brewnix/inference-iface/blob/main/docs/hypermesh-preempt-v0.md) (`hypermesh.sell_pause` `{device_id, until?}`)  
**Not this PR:** Host actuator, Path B, public-internet network design, GHCR pull

Hypermesh (also Hyperme.sh). Never bare Hyperme.

Brewnix proposes `hypermesh.sell_pause`. Spanopticon enqueues job kind `sell_pause`. Host executes and reports posture. CP must not pretend the Host applied a pause.

## Job kind

`sell_pause`

Do **not** reuse `path_b`. Path B is certification (`path_b_state`: `uncertified` | `green` | `suspended`). Path B ≠ sell.

Existing kinds stay: `path_b` | `instance_check` | `lease_start` | `lease_stop` | `sell_pause`.

## Job body (Host pull)

Same `AgentJob` envelope as `lease_stop`. Host polls `GET /api/v1/hypermesh/agent/jobs?device_id=<uuid>`.

| Field | Required | Notes |
|-------|----------|--------|
| `job_id` | yes | UUID |
| `kind` | yes | `sell_pause` |
| `device_id` | yes | Box to pause selling on |
| `until` | no | RFC3339 pause deadline. Omit = pause until Host/CP says otherwise |
| `lease_id`, `catalog_id`, `image_ref`, `runtime`, `suite_id`, `ticket` | no | Unused for this kind. Null / omit |

No `reason_code` on the job. No prompt bodies.

## Job result (Host POST)

`POST /api/v1/hypermesh/agent/jobs/{job_id}/result`

| Field | Required | Notes |
|-------|----------|--------|
| `passed` | yes | Host applied (or confirmed) the pause. `true` is not allowed with `sell_state=n/a` |
| `sell_state` | **yes for this kind** | Host-reported. `selling` \| `paused` \| `draining` \| `off` \| `n/a` |
| `until` | no | RFC3339. Echo or Host-effective deadline |
| `device_id` | no | Echo. If sent, must match the job |
| `image_hash` | no | Unused for this kind |

CP records Host-reported `sell_state` only. Enqueue is not an apply. Missing `sell_state` is `400`, not a silent `paused`.

## Enqueue channel

**Same agent-jobs channel as `lease_stop`.**

1. CP writes a `CertJob` with `kind=sell_pause` into the tenant job store (`hypermesh_jobs` / in-memory `store.jobs`).
2. Host pulls it on `GET /api/v1/hypermesh/agent/jobs`.
3. Host posts the result on `POST /api/v1/hypermesh/agent/jobs/{job_id}/result`.

Entry points that write that channel:

- `enqueue_sell_pause(store, tenant_id=…, device_id=…, until=…)` — same store as `_enqueue_lease_stop`
- `POST /api/v1/hypermesh/jobs` with `kind=sell_pause` (human host owner or host support operator). The same additive JWT door routes `lease_stop` / remint `lease_start` (via `enqueue_lease_stop` / `_enqueue_lease_start`) when `lease_id` is present. Does not replace `POST /site/jobs`.
- Site machines can read site-scoped job results through [the Brewnix executor bridge](brewnix-executor-bridge-v0.md).

Do **not** invent a second bus. Not the Postgres event log, not Service Bus, not a WebSocket, not PAIR, not a local Host RPC named `hypermesh.sell_pause`.

`reason_code` stays on the Brewnix envelope / receipt. It is not a Host job field.

## Heartbeat / posture Host must surface

Today Host loops **enroll → heartbeat → jobs**. Until Host has a sell actuator, `sell_state` is `n/a`.

| Surface | Field | Rule |
|---------|-------|------|
| `POST /agent/heartbeat` request | `sell_state?` | Host **must** send current sell posture once an actuator exists. Omit = leave last known. |
| `POST /agent/heartbeat` response | `sell_state` | Last Host-reported value. Default `n/a`. |
| Heartbeat response | `path_b_state` | Certification only. **Not** sell posture. |
| Job result | `passed`, `sell_state`, `until?`, `device_id?` | Source of truth for a `sell_pause` cycle |
| Portal `GET /devices?view=portal` | `sell_state` | Echo last Host report (operators) |
| Site `GET /site/devices/{device_id}` | `sell_state` | Same last Host report (Brewnix site token). Live source after `lease_stop` / `until` expiry. [heartbeat-sell-state-v0](heartbeat-sell-state-v0.md) |

Brewnix copies **Host-reported** `sell_state` onto `fyber.receipt/v0` `posture.sell_state`. Do **not** copy CP `path_b_state` into `sell_state`. Do **not** invent `paused` because a `path_b` job ran or because CP enqueued `sell_pause`.

No prompt bodies on heartbeat, job result, the event bus, or `hypermesh.*` events.

## Host gap (do not pretend-success)

This schema does **not** implement a Host sell actuator. If Host cannot apply a pause, it must post `passed=false` and a real `sell_state` (`selling` or `n/a`, not a fake `paused`). Policy / Brewnix then records `execution.status: failed` (or hold / propose).

## OpenAPI

Pydantic models on this service are the schema:

- `JobKind` includes `sell_pause`
- `SellState` = `selling` \| `paused` \| `draining` \| `off` \| `n/a`
- `AgentJob.until`, `JobCreate.until`
- `JobResultBody.passed`, `sell_state`, `until`, `device_id`
- `AgentHeartbeatRequest.sell_state`, `AgentHeartbeatResponse.sell_state`
- `HostStatus.sell_state`, `SiteHostPosture.sell_state`

See `/openapi.json` → `components.schemas` (`JobKind`, `SellState`, `AgentJob`, `JobCreate`, `JobResultBody`, `AgentHeartbeatRequest`, `AgentHeartbeatResponse`, `HostStatus`, `SiteHostPosture`).

## Resume

There is no separate resume job kind; a new kind would change the published job events that embed the kind enum. To resume, the plane enqueues a `sell_pause` whose `until` is the plane's current time:

- `POST /api/v1/hypermesh/jobs` with `{"kind": "sell_pause", "device_id": …, "resume": true}` (the dashboard Resume selling control), or `enqueue_sell_resume(store, tenant_id=…, device_id=…)`. `resume` with `until`, or with another kind, is `422`. Every `POST /jobs` kind, pause and resume included, needs the device's host organization (the durable host grant, as for device registration), host support (`operator:support`), a purpose=service exchange or the internal token; another organization gets `403` and an unknown device `404`. Resume makes the host eligible for work again, so the check runs on the plane, not only in the dashboard.
- The Host treats a pause whose `until` is not after its clock as a resume: it clears the pause and reports `sell_state=selling`. An older Host stores the ended pause, reports `paused`, and returns to `selling` on its next posture check, which the next heartbeat reports.
- During a Host maintenance hold the resume is refused with `passed=false` and `sell_state=paused`.
- The latest request wins. A request whose `until` (including none) differs from a pending `sell_pause` for the device closes that job (`failed`, `dispatch_skip_reason` set) and creates a new one, so pause, resume and pause again while the Host is offline ends paused. A request with the same `until` returns the pending job. The Host may already have pulled the closed job; its late result is ignored and does not change the device's `sell_state`.
- Hosts start selling as soon as certification passes. The owner pauses and resumes from the dashboard, the local owner console or `sudo hypermesh-deploy sell pause` / `sell resume` on the Host.

## Default selling and private hosting

After device certification, an eligible idle Host still reporting `n/a`
receives the ordinary resume command on a fully authenticated poll.
Plane waits for Host confirmation before reporting selling. Updates,
reboots, pauses, retirement and selling holds still take precedence.

The [owner privacy choice](organization-self-use.md#private-hosting)
is stored separately. Heartbeats, software changes and pause or resume
commands cannot overwrite it. Existing hosts start with privacy off.
