# Hypermesh control plane

Hypermesh is the tenant-scoped control plane for certified hosts, model leases and gateway access.

Folder and package are **`hypermesh` / `hypermesh_service`**. Never `products/hyperme`.

The service uses one configured control-plane URL and preserves the current host and gateway contracts during independent peer updates.

## Hardware shape and connectivity

Hardware shape uses stable CPU, GPU and memory facts. WAN link rate, artifact
download rate and tunnel throughput do not enter the shape key, certification
measurement or class reference. Local decode throughput is measured in tokens
per second on the assigned runtime. The advertised speed of a network link
does not establish sustained bandwidth.

Host status reports tunnel readiness separately from certification. It derives
the current reason from heartbeat age, allocation, peer acknowledgement and
the latest tunnel health. Recovery uses the existing host heartbeat and tunnel
synchronization. The readiness field does not add a rental admission rule.

This repo is the control plane only. There is no Go host agent here and no vendored firmware.

## Sustained decode series

A host that advertises `certification_series_v3` can receive a
`sustained-decode-v3` assignment. This checks full context, runs one warm-up
and times three separate local decode repetitions. Plane stores the median,
the max-minus-min spread, and the revision of the matching AIuditor reference.
A single timing cannot qualify against that reference.

The initial comparison keeps the existing 10% lower tolerance. Faster medians
are accepted when the sample spread stays within twice that tolerance relative
to the sample median and the thermal check passes. An unstable series enters
the existing bounded retry path. These initial limits reuse the current policy
and can be adjusted as repeated measurements accumulate. Hosts and reference
owners that only support v2 retain the v2 path.

## Program vs measurement boundary

Optional memory protection selection is staged: `POST /leases` accepts
`protection_requirements` containing `physical_memory`, `confidential_execution`,
or both. Authenticated `GET /renter/hosts` accepts repeated query parameters with
the same name, and chooser rows expose `qualified_protection_modes`. Omission or
`[]` preserves ordinary selection. No independent protection approval registry
or live verifier exists yet, so qualified modes are empty, protected host lists
are empty, and protected checkout returns 409
`protection_qualification_unavailable` before payment or workload enqueue.
Device binding never bypasses that gate. Host evidence and existing Path B
certification cannot self-grant a mode. See the
[qualification pack](https://github.com/FyberLabs/hypermesh-host/blob/main/docs/memory-protection-qualification.md)
for firmware configuration, hardware tests and the production acceptance path.

| Owns | Product |
|------|---------|
| Class envelopes, core cert suite membership, admission verdicts, campaigns | [AIuditor](../aiuditor/README.md) (program). Witness `GET /hydrate` includes envelopes, suite_members, admissions; grants stay off the witness role. |
| Scorecards, catalog tags (`certified` / `tokens_per_sec` / `image_ref`), leases, device `lab` flag, agent jobs | **This service** (measurement + lease store) |

**Split.** Lab envelope soaks (`kind=path_b`, `Device.lab=true`) measure on Hypermesh, stamp the lease catalog via `_tag_catalog` / `POST /agent/scorecard`, and hop `POST /api/v1/aiuditor/envelopes` so the program records the class envelope. Daily crawl intake calls `POST /api/v1/hypermesh/lab/soaks` to pick one ready lab host and optionally enqueue `lab_pull` (host would fetch weights; plane never downloads) before the soak. Enrolled hosts run `kind=compact_cert` against AIuditor suite membership (`GET /api/v1/aiuditor/suite?class_id=` when `AIUDITOR_SERVICE_URL` is set; otherwise local `core_suite.py` mirrors `POST /suite/seed`: `pack-v1` / `llama-3.1-8b-q4` for `agx-large` and `nx-volume`). Compact-cert fail suspends like Path B fail. Sibling boxes inherit the class catalog; they do not re-soak Qwen32B / Llama70B.


## What this service is

Compose host port **8010**. One Hypermesh marketplace RLS tenant. Hosts are organizations. Renters are users. The deployment configures its payment provider.

Two lease kinds in one service. Do not collapse them.

| Kind | What the renter buys | Price |
|------|----------------------|-------|
| P1 `p1_hardware` | Certified box, BYO weights | Hourly reserved |
| P2 `p2_loaded_model` | Certified loaded catalog instance | Per 1k tokens + loaded-hour minimum |

Lease accounting uses scoped references and integer quantities. See the accounting configuration below for backend selection.

Realtime prices come from the external [hypermesh-pricing](https://github.com/FyberLabs/hypermesh-pricing) service (v0.1.1 HTTP contract), not from this process. Compose runs it as `hypermesh-pricing` on the internal network only (no host port), image `ghcr.io/fyberlabs/hypermesh-pricing:v0.1.1`. `HYPERMESH_PRICING_IMAGE` defaults to that version. A timer in this service, same shape as fleet health, posts `POST /v1/rounds/realtime` every `HYPERMESH_PRICING_ROUND_INTERVAL_S` seconds (default 900) to `HYPERMESH_PRICING_URL` (default `http://hypermesh-pricing:8080`). The client budget is 2 seconds, 3 attempts, jittered backoff, and 90 seconds for the round. `HYPERMESH_PRICING_ROUNDS_ENABLED` turns that timer on or off. Unset, it stays off when `FASTAPI_ENV=production` and on when `FASTAPI_ENV=test`. The service is behind the Compose profile `pricing` so a laptop `docker compose up` does not start it; `scripts/compose-vm.sh` enables that profile. The test-plane overlay defaults the flag to 1. A production VM must set `HYPERMESH_PRICING_ROUNDS_ENABLED=0` until it is approved. The bearer is `PRICING_SERVICE_TOKEN`. `refresh-test.sh` injects it by name from Key Vault secret `spanopticon-test-pricing-service-token`, the same way it injects `spanopticon-test-hypermesh-internal-token`. The vault object is a separate infra change. Laptop compose uses `dev-pricing-service-token`. If rounds are enabled and the URL or token is empty, startup logs one error and does not start the timer. One replica holds a Postgres advisory lock on a dedicated connection for the round; the insert is `ON CONFLICT DO NOTHING`, so a second writer does not call the engine again and does not replace `lottery_seed_commit`. The lottery seed is HMAC-SHA256(`PRICING_SERVICE_TOKEN`, `hypermesh-lottery-v1|` + `round_id`), so a crash retry reuses the Idempotency-Key. Open orders are sent with remaining hours. A cleared round is stored once (`round_id` and `request_hash`). Engine failure and degraded output write `hypermesh_pricing_alerts` and leave the last positive pool price in place. A degraded round stores no fills and does not reveal the seed; those orders stay open for the next bucket. There is no in-process clearing fallback. `GET /api/v1/hypermesh/internal/pool-prices` is the internal-token read of those quotes. Offers, checkout, and the public catalog do not read them yet. Token throughput is not sent on this round; a later per-token quote has to use scorecard `decode_tok_s`.

Host heartbeat loss fails live leases. A stale heartbeat on its own only blocks new offers and lease starts. When a host with a `starting` or `active` lease sends no heartbeat for the fleet stale window (`heartbeat_stale_s`, default 180 seconds) plus `HYPERMESH_LEASE_OFFLINE_GRACE_S` (default 120 seconds), a timer in this service (every `HYPERMESH_LEASE_OFFLINE_SWEEP_INTERVAL_S`, default 30 seconds) fails the lease with reason `host_offline`. The failure goes through the same path as other host failures: payment provider `/billing-records/{id}/undelivered` applies the host-failure refund rule. The failure time is the host's last heartbeat (not before activation), so time after the host went silent is not charged. A heartbeat inside the grace period keeps the lease. The clock starts no earlier than this process's start, so a plane restart gives every host the full window. Each pass walks persisted tenants (not tenant ids a request may have added to memory), takes a per-tenant advisory lock so one replica sweeps a tenant at a time, and reads only `starting` and `active` lease rows. Replicas claim the lease with a conditional update on `failed_at`, so one replica fails it and the billing row is settled once. Every other failure path (job results, violations, de-enroll, window checks) records `failed_at` through the same conditional update and settles from the stored row; a caller that loses to an existing failure time does not write its own and leaves settlement to the caller that recorded it (or a later sweep). Window completion, a clean lease stop and a paid-lease close use the same conditional update, so none of them can end or refund a lease that has a recorded failure. A paid-lease close (operator or internal after renter early close was removed) claims the lease as `refunded` and stores `close_requested_at` in one conditional update, then revokes the ticket and tunnel and queues the lease stop before it calls payment provider. If the settle call raises for any reason, including a 4xx response or a missing internal credential, the lease is not put back: it stays `refunded` with no `ended_at` and access already revoked, and the sweep ignores it. A repeat close (on any replica) retries the same settlement with the stored close time, and payment provider returns the first settlement it stored. The close finishes with one conditional update that sets `ended_at` and the charged amount, so concurrent retries record one payout. A recorded failure on a lease that is still live is finished by a later sweep `HYPERMESH_LEASE_OFFLINE_RETRY_S` (default 120 seconds) after it was due, even if the host has come back; payment provider returns the first settlement for a repeat call.

Completed windows and successful public lease-stop results settle actual delivered
minutes through the payment owner before finishing accounting. Delivery starts at
activation, is bounded by the original contract deadline, and is never extended
by delayed payment settlement or a late stop acknowledgment. Unused time is
refunded; the host payout uses only the delivered gross. `/complete` refuses a
window that has not ended, preserving operator-only early closure through `/close`.

A completed-window claim uses status `suspended`, records `close_requested_at`, and
leaves `ended_at` empty until settlement succeeds. A retry on another replica or
a duplicate successful stop result uses that same time and original reserved
amount. Only the conditional finish moves it to `ended` and writes the audit and payout
event. Transfer dispatch sees the existing nonterminal `suspended` state until
settlement completes; it cannot pay an old host share during reconciliation.
Payment acceptance releases a closing suspension only after its ticket is
durably revoked, its tunnel is detached or revoked, and a passed stop
is stored. A pending or failed stop keeps capacity reserved.
Partial preparation still holds the host. Stop insertion is serialized per lease
and reuses a pending or passed result, so refund retries cannot enqueue a late
stop after the next reservation starts.
Ordinary suspensions still hold the host; the device lock and live-lease claim
continue to serialize competing payments. An
operator `/close` can reconcile a legacy ended window that lacks a close
checkpoint and overstates delivered time: the owner atomically preserves its
original end in the close checkpoint before contacting payment provider. It does
not extend the contract, reopen access, or rewrite audit history. The original
ended audit is read from persistence as repair context on every retry; its
completion audit and ended event are preserved while the corrected payout is
published. Successful public stop results cannot be overwritten as failures. Completed
settlements cannot be claimed again. Zero-delivery reconciliation removes any stale payout from historical completion.
Failure settlement also caps billable delivery at `contract_until`, retaining the
raw detection timestamp for audit.
Public stop retries do not depend on the optional result hash; private evidence checks still apply. Missing payment-owner configuration leaves
billable completion unsettled. These are private lifecycle changes; shared
contracts, control-plane 0.8.0 and hm1/v=1 stay unchanged.

[Recurring certification](docs/host-recertification.md) adds software-bound daily renewal, idle scheduling, stale placement gates and job-bound host measurements. The rollout requires the matching agent and owner migration.

Host enrollment queues certification. Lab boxes get a lab envelope soak (`path_b`), and enrolled renter boxes get `compact-cert` for the core suite. The host pulls the approved runtime tag and takes a timed sample. The seeded TEST Llama workload uses `ghcr.io/hyperme-sh/llama-runtime:latest`. `tokens_per_sec` comes from the latest qualifying sustained scorecard for the same catalog row, class, and runtime tag. Checkout fails closed until that scorecard exists. Compact-cert samples do not update the catalog. [Runtime channels](../../docs/runtime-channels.md).

Plane approves the seeded Llama repository by default. Deployments can approve
additional repositories through `HYPERMESH_RUNTIME_IMAGE_REPOSITORIES`. An unset
or empty list allows only the seeded repository. Invalid lists cause runtime
selection to fail closed.

Lease states: `offered` → `paid` → `starting` → `active` → `ended` | `failed` | `refunded`.

Production seed contains classes/catalogs, not a placeholder host. Browser-approved [host registration](docs/host-registration.md) creates an uncertified device with `sell_state: n/a`. The legacy enroll-token path below still exists. Path B uses **`thin-v1`** for the AGX class (host treats empty `suite_id` as `thin-v1`). Operator `POST …/devices/{id}/enroll-token`; agent enrolls with `hm_dev_` and can pull jobs. Path B may go green on a non-empty result `image_hash` (host telem / OS digest is OK) but that hash does **not** stamp the catalog. Catalog `image_ref` carries the approved runtime tag. `tokens_per_sec` stays empty until a sustained scorecard matches that tag. `lease_start` stamps `file_hash` from the GGUF hash and does not write `image_ref` or `tokens_per_sec`. The host job body field `image_ref` carries the approved catalog runtime tag. Host refuses an empty runtime. Do not copy `file_hash` into the job body. Empty result `image_hash` fails that job — no catalog stamp, no lease activate, no ticket. No fake hash. Heartbeat `loaded_model_hash` is telemetry only (`Device.last_loaded_model_hash`). Customer chat stays on the Fyber gateway, not `POST /renter/chat/completions`.

| Piece | Path |
|-------|------|
| Classes | `GET /api/v1/hypermesh/classes` (public, `public_sku=true` only, no key) |
| Catalog | `GET /api/v1/hypermesh/catalog` (public Full Model list, public classes only, no key) |
| Devices | `GET/POST /api/v1/hypermesh/devices` (`?lab=true|false` filters lab soak hosts) |
| Leases | `POST/GET /api/v1/hypermesh/leases`, `POST …/leases/{id}/complete` |
| AIuditor tickets | `POST /api/v1/hypermesh/auditor-tickets` — purpose=ir Ed25519 grant, no payment credential. Not fyber.auditor inbox. |
| Host / lease jobs | `POST /api/v1/hypermesh/jobs` (`path_b` lab envelope, `compact_cert` enrolled core suite, `instance_check`, `sell_pause`, `lease_stop`, remint `lease_start`) — primitive enqueue, not the host-certification workflow |
| Host onboarding check | Device-authenticated `POST …/agent/onboarding/check`: nonce-bound identity/protocol check, strict authenticated AIuditor suite probe and read-only readiness snapshot; no activation or selling authority. See [host registration](docs/host-registration.md). |
| Path B bench reads | `GET /api/v1/hypermesh/devices/{id}/path-b/runs`, `GET /api/v1/hypermesh/path-b/runs/{run_id}` (portal-safe; measured fields null until stored; no raw llama-bench / tegrastats) |
| Health | `GET /api/v1/health/` |
| fyber.auditor v0 | `POST/GET /api/v1/auditor/v0/tickets`, `POST …/resolve`, `POST …/ack` |

`GET /classes` and `GET /catalog` are public. No Bearer and no `X-Tenant-ID`: the marketplace list, `public_sku=true` classes only. Thor stays seeded `public_sku=false` and is not listed. Catalog rows whose class is not public are omitted. Checkout (`POST /leases`), lease reads, chat, and host/router credentials stay authenticated. P1 create for a lab class is **404 Hardware class not found**. Customer 409s: P1 `no box available`, P2 `nothing certified to run this`, and a live lease. After a plane restart, host selection and lease start wait one heartbeat interval plus a small margin before treating a host as stale. Over that budget, or over the waiter cap, the response is **503** `host_unavailable_transient` with `Retry-After`. An uncertified catalog stays 409. `POST /renter/chat/completions` stays an endpoint that always returns 409.

Create lease calls the configured payment provider `POST /api/v1/payments/usd/lease-payments`, commits the pending binding, then opens card Checkout. `payment.succeeded.v3` wakes an authenticated owner read; the same periodic reconciler works without the event and moves the lease `paid` → `starting`, allocates the host WireGuard peer (reuse on later leases), and enqueues `lease_start`. The owner Postgres outbox relays authenticated HTTP notifications to the owner Postgres inbox. The lease becomes `active` only after the agent acks the tunnel (or a reused peer already has `ack_applied`) and posts `lease_start` passed with a non-empty result `image_hash` (model digest). That is when the signed ticket is issued and when catalog `file_hash` is stamped. `image_ref` and `tokens_per_sec` stay on the scorecard.

Checkout `metadata` is an optional string map on payment provider so the checkout session and billing row can carry `lease_id`. Correlation still works from `billing_record_id` on the lease.

### Events (`controlplane.events.v1` only)

Postgres is the only event store. The HTTP relay transfers committed owner outbox events to tenant-scoped owner inboxes; it does not read a peer database. Payment notifications trigger authenticated reconciliation. Unit contracts use mocked transactions, with real database coverage in the scheduled nightly batch.

| `event_type` | When |
|--------------|------|
| `hypermesh.device.enrolled.v1` | Device accepted after Path A + enroll |
| `hypermesh.cert.path_b.passed.v1` | Suite green |
| `hypermesh.cert.path_b.failed.v1` | Suite failed; new leases suspended |
| `hypermesh.instance.check.failed.v1` | Loaded-instance check failed; drop product 2 |
| `hypermesh.lease.started.v1` | Lease became `active` |
| `hypermesh.lease.ended.v1` | Green window completed |
| `hypermesh.lease.failed.v1` | Mid-lease fail / refund path |
| `hypermesh.lease.outcome.v1` | Execution/certification facts and delivered cents; payment provider owns payout decisions |

Payloads: ids, class, catalog id, hashes, pass/fail, integer cents / USDC atoms. No raw enroll tokens, payment credentials, host private keys, or renter prompts.

## Agent contract (HTTP)

The Go host agent stays out of this repo. These are the control-plane shapes.

**Enroll token (operator).** Seed AGX is pre-enrolled with no `enroll_token_hash`. Issue a one-time token so the box can enroll:

```http
POST /api/v1/hypermesh/devices/{device_id}/enroll-token
X-Tenant-ID: <marketplace-tenant>
Content-Type: application/json

{"role": "host"}
```

```json
{"enroll_token": "<one-time>", "role": "host"}
```

`role` is optional on mint and on `POST /devices` (create default **host**). Spanopticon persists that pin on the device before enroll. Omit / `null` / missing `role` on mint — including empty JSON `{}` — keeps the device's existing role. Only an explicit `role` field changes the pin. Seed Fyber AGX stays `host`.

**Enroll.**

```http
POST /api/v1/hypermesh/agent/enroll
X-Tenant-ID: <marketplace-tenant>
Content-Type: application/json

{"enroll_token": "<one-time>", "image_hash": "optional"}
```

```json
{"device_id": "<uuid>", "credential_prefix": "8-char prefix", "device_secret": "hm_dev_…", "role": "host"}
```

`role` is `host` | `router` | `plane`. Default **host**. Binary on disk is not the role; the operator pin on token mint / device create is the role. `POST /agent/enroll` does not trust a free agent body role — it returns the mint-pinned role. An optional body `role` must match the pin or **422**. Unknown roles **422**. Router credential issue (`POST /internal/routers`) pins `router` unless another role is passed.

`device_secret` is shown once. SHA-256 is stored. `credential_prefix` is the first 8 characters after `hm_dev_` (support). A used token 409s.

### Managed fleet enrollment and shared capacity

`HYPERMESH_MANAGED_FLEET_BINDING` declares the tenant UUID, host organization
UUID and lowercase alias allowlist under `tenant_id`, `host_org_id`, `aliases`
and its subset `shared_aliases`.
An authenticated device writer within that organization can predeclare a model
host with serial `managed-fleet:<alias>`. A shared production host uses serial
`managed-fleet:shared:<alias>`, which refuses offers when its authority binding
is missing. Both start with pending intake.
`POST /api/v1/hypermesh/agent/enroll/{device_id}` binds its token and alias to
the host's WireGuard public key and credential verifier. The row update consumes
the token under lock, marks the device paused and publishes the owner event.
An identical retry returns 204. A pending row can receive a replacement token
while enrolled rows keep their existing credentials.

Use [database discovery](../../deployment/shared-host-capacity.md#login-scoped-device-discovery)
or configure `HYPERMESH_SHARED_CAPACITY_DEVICES` with local tenant/device pairs
and `HYPERMESH_SHARED_CAPACITY_DSN` with that Plane's own role and an authenticated
PostgreSQL TLS connection. Install [the capacity schema](../../deployment/shared-host-capacity.sql)
in its authoritative database and map both Plane roles to the same slot per
physical machine. Both must run the reservation path before a shared host can
accept checkout in both environments. Drain outstanding bookings before the
first binding. Keep reservations and terminal replay records across database
restarts and redeploys. Successful recovery releases capacity after a completed
owner stop and revocation, or after a terminal unstarted lease has no job,
ticket or tunnel.

`HYPERMESH_WG_OVERLAY` sets a private IPv4 /24 for new peers. Use the first
usable IP for the corresponding Gateway. Keep a deployed overlay stable
across redeploys.

Heartbeat, job pull, result, tunnel, and update checks require `Authorization: Bearer <device_secret>` and `X-Tenant-ID`. `device_id` in body or query is a cross-check: **401** if the secret is missing or wrong, **403** if it does not match the device.

**Heartbeat.**

```http
POST /api/v1/hypermesh/agent/heartbeat
Authorization: Bearer hm_dev_…
{"device_id": "<uuid>", "image_hash": "…", "loaded_model_hash": "…", "uptime_s": 3600, "thermal_c": 52.1, "sell_state": "selling"}
```

```json
{"device_id": "<uuid>", "path_b_state": "green", "sell_state": "selling", "accepted_at": "…"}
```

Last `thermal_c`, `uptime_s`, `loaded_model_hash`, and Host-reported `sell_state` are persisted on the device. Heartbeat `loaded_model_hash` is telemetry only — it does not stamp the catalog or certify Path B. `path_b_state` is certification only. It is **not** sell posture. Default `sell_state` is `n/a` until Host reports one. See [sell-pause-v0](docs/sell-pause-v0.md).

**Agent updates.** Hosts on a channel fetch a signed release without a GitHub token. This is the contract hypermesh-host PR #51 calls: `GET /api/v1/hypermesh/agent/updates/{channel}?device_id=<uuid>` with the device secret. `channel` is `test` or `prod`. Anything else is **422**. Missing `device_id` is **422**. A secret for a different device is **403**.

```json
{
  "channel": "test",
  "version": "0.0.0",
  "commit": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
  "release_id": "42-bbbbbbbbbbbb",
  "build": 42,
  "artifacts": [
    {"name": "checksums.txt", "sha256": "<64-hex>", "size": 180, "url": "https://<account>.blob.core.windows.net/<container>/test/42-bbbbbbbbbbbb/checksums.txt?<sas>"}
  ]
}
```

`release_id` and `build` are added. `channel`, `version`, `commit`, and `artifacts[{name, sha256, size, url}]` stay. `build` is a JSON integer from 1 through the int64 maximum, returned unchanged. The host uses it for replay protection. The plane does not compare it with a previous build. On test, `release_id` must be `{build}-{commit[:12]}`. On prod it must equal `version` (`X.Y.Z`). A mismatch is **503**.

Layout this plane assumes (so host and infra can align):

- The publisher uploads an immutable directory, then writes `channels/{channel}.json` last. Test directories are `test/<build>-<first 12 hex of commit>/`. Prod directories are `prod/<X.Y.Z>/`, and that `release_id` equals `version`. `build` is at least 1 on both channels. There is no `test/0.0.0/` overwrite and no `current.json`.
- The index is `{channel, version, commit, release_id, build, artifacts:[{name, sha256, size}]}`. `release_id` is copied into the response unchanged and selects the directory. A missing or wrong-shaped `release_id` is **503**. The plane does not substitute `version`. `commit` is 40 lowercase hex characters, copied as written. `sha256` is 64 lowercase hex characters, copied as written. `size` is a positive integer. `name` is one file name: no `/`, no `\`, and no `..`.
- Names are the hypermesh-host release assets: `release.json`, `checksums.txt`, `checksums.txt.sig`, `checksums.txt.asc`, `hypermesh-release.pub`, and `hypermesh-agent_<version>_linux_{arm64,amd64}`.

Any other top-level key, or any artifact key other than `name`, `sha256`, and `size` (`url`, `path`, `blob`), is **503**. The plane relays a valid index. It does not verify the GPG signature or the sha256; the host does. It does not list the container. Until `channels/{channel}.json` exists, this route is **204**. A malformed index is **503** for the whole request: the log line is a reason code, and the body has no artifact list and no SAS.

Update URLs use managed-identity storage delegation. Storage account, container and identity configuration belong to deployment setup; no account key or connection string is embedded in the service. Logs omit signed query strings.

**204** with an empty body when `channels/{channel}.json` is absent (nothing published). **503** with `Retry-After` when storage is unreachable, unconfigured, or the index is not usable (including a channel field that does not match the path, a bad name, a bad sha256, or a non-positive size). **429** with `Retry-After` when this device is over its limit (`HYPERMESH_UPDATE_RATE_LIMIT` per `HYPERMESH_UPDATE_RATE_WINDOW_S`, default 30 per hour). Another device keeps its own budget.

**Job pull.** `GET /api/v1/hypermesh/agent/jobs?device_id=<uuid>` returns one pending job or **204**.

```json
{"job_id": "<uuid>", "kind": "path_b", "device_id": "<uuid>", "lease_id": null, "catalog_id": null, "image_ref": null, "runtime": null, "backend": null, "suite_id": "thin-v1", "ticket": null, "until": null}
```

`kind` is `path_b` | `compact_cert` | `instance_check` | `lease_start` | `lease_stop` | `sell_pause`.

`lease_start` includes `lease_id`, `catalog_id`, `image_ref` (the approved catalog runtime tag, with an empty value when no tag is available), `runtime` `"nvidia"`, and optional `ticket` (host may ignore). Lab `path_b` for the seed AGX uses `suite_id` `thin-v1`. Enrolled `compact_cert` uses `suite_id` / `catalog_id` from AIuditor `GET /suite` when `AIUDITOR_SERVICE_URL` is set, else local `core_suite.py` (`pack-v1` / `llama-3.1-8b-q4`). Host treats empty `suite_id` as `thin-v1`. The host wire keeps `image_hash`, `image_ref` and `loaded_model_hash`. Do not collapse the runtime image reference into GGUF `file_hash`.

`lease_stop` includes `lease_id`.

`sell_pause` includes `device_id` and optional `until` (RFC3339). Same jobs channel as `lease_stop` (`GET /agent/jobs`). Do **not** reuse `path_b`. Path B ≠ sell. Locked in [sell-pause-v0](docs/sell-pause-v0.md).

**Result.**

```http
POST /api/v1/hypermesh/agent/jobs/{job_id}/result
{"passed": true, "image_hash": "required-for-path_b-compact_cert-and-lease_start", "sell_state": "paused", "until": "optional-rfc3339", "device_id": "optional-echo"}
```

`sell_pause` results **require** Host-reported `sell_state` (`selling` | `paused` | `draining` | `off` | `n/a`). `passed=true` with `sell_state=n/a` is rejected. Enqueue is not an apply.

Job body `image_ref` on `lease_start` carries the approved runtime tag from `catalog.image_ref`. Catalog `file_hash` is GGUF content sha256 (volume-mount / artifact identity) and is **not** copied into the job body. Job result `image_hash` is required and non-empty for Path B / compact-cert green and for `lease_start` catalog `file_hash` stamp + activate + ticket. Path B / compact-cert `image_hash` is host telem / OS digest and does **not** stamp `llama-3.1-8b-q4`. `lease_start` writes `file_hash` only. `POST /agent/scorecard` from a **lab** device with an approved runtime tag and a timed sample records runtime. `tokens_per_sec` updates only when that tag matches the catalog runtime and the sample is a sustained finite rate above 0. The newest such scorecard wins. `passed=true` with empty `image_hash` **fails that job**. A hash is never derived from the job body, catalog, or heartbeat. Heartbeat `loaded_model_hash` is telemetry only.

**Scorecard.** The host posts this with the device secret after `path_b` (lab envelope) or `compact_cert` / `instance_check`. The gateway accepts that bearer. A missing sample does not tag the catalog. Non-lab devices never tag. Lab timed samples also hop `POST /api/v1/aiuditor/envelopes` (program record); catalog stamp stays on Hypermesh.

**Bench import.** Startup never imports benchmark results. An operator runs the import explicitly for one existing enrolled device, and a result older than that device's enrollment is rejected. The import records a historical scorecard with the measured rate, source revision, file hash, and observed image reference for verification. It does not tag the catalog or certify anything. Qualification and checkout use scorecards for the approved runtime tag.

Run `python -m hypermesh_service.bench_import --device-id <uuid> --file <local json> --source-repo <repo> --source-commit <sha> --source-path <path>`. It reads only the local file and does not fetch. `DATABASE_URL` is the service database. hypermesh-bench does not sign results. A file that claims a signature is rejected, and the published path is rejected when the bytes differ. Importing the published llama-3.1-8b-q4 result stores a scorecard with `decode_tok_s` 8.27; `GET /api/v1/hypermesh/catalog` keeps `tokens_per_sec` unset until a lab scorecard for the approved runtime tag updates it.

```http
POST /api/v1/hypermesh/agent/scorecard
Authorization: Bearer hm_dev_…
{"device_id": "<uuid>", "catalog_id": "llama-3.1-8b-q4", "image_hash": "<telem>", "runtime": "nvidia", "prompt_pack": "pack-v1", "image_ref": "ghcr.io/hyperme-sh/llama-runtime:latest", "sample_ms": 800, "decode_tok_s": 12.5, "sustained": false}
```

**Runtime image reference.** Catalog rows, jobs and scorecards store the runtime image in `image_ref`: an image reference with an explicit version or channel tag, such as `ghcr.io/hyperme-sh/llama-runtime:latest` (catalog runners). `GET /api/v1/hypermesh/catalog`, the portal scorecard view and operator reads return `image_ref`. There is no digest pinning. A digest only records what a tag resolved to and never selects what runs: a bench import keeps the observed `repository@sha256:` reference on its historical scorecard, and that scorecard never tags the catalog. Agent job, scorecard, sustained measurement and certification report payloads use `image_ref`. Certification manifests also use `image_ref` on the wire. Private model grants use `runtime_image_ref`. The canonical hash inputs for frozen lab bindings, stored certification manifests and threshold policies use `image_digest`. Migration `0041.sql` gives `hypermesh_catalog`, `hypermesh_jobs` and `hypermesh_scorecards` the `image_ref` column.

`active` + `hypermesh.lease.started.v1` only after tunnel ack **and** `lease_start` `passed=true` with a non-empty result `image_hash`. Empty `image_hash` does not go `ACTIVE` and does not issue a ticket. `lease_stop` detaches the ticket and does not drop the host peer. Path B fail / `POST /devices/{id}/deenroll` is the host-level peer drop.

**Tunnel.** One WireGuard peer per HOST. First allocate mints the **server** keypair + `client_address`; later leases reuse them. The **host** generates its private key on the box and POSTs only the public key. TEST and local development use `HYPERMESH_WG_ENDPOINT` (default `wg.test.hyperme.sh:51820`) and `HYPERMESH_WG_OVERLAY` (default `10.77.0.0/24`). With `HYPERMESH_DEPLOYMENT_TIER=production`, Plane does not seed the TEST gateway row and refuses to start without `HYPERMESH_PRIMARY_GATEWAY_ID`, `HYPERMESH_PRODUCTION_WG_ENDPOINT`, and `HYPERMESH_PRODUCTION_WG_OVERLAY`; marketplace host tunnels use only those production values. Register the production Gateway credential with the owner `register_gateway` job using the same `HYPERMESH_PRIMARY_GATEWAY_ID` as the service (see [gateway registration](../../docs/features/gateway-registration.md)).

```http
GET /api/v1/hypermesh/agent/tunnel
```

**200** or **204**:

```json
{"tunnel_id": "<uuid>", "lease_id": "<uuid>", "status": "allocated", "endpoint": "wg.test.hyperme.sh:51820", "server_public_key": "…", "peer_public_key": "…", "allowed_ips": "10.77.0.0/24", "client_address": "10.77.0.2/32"}
```

GET never includes `peer_private_key`. That field is excluded from the agent response. An **allocated** tunnel with no host public key (`device.wg_public_key` and `tunnel.peer_public_key` both empty) is **409** `{"code": "peer_public_key_not_registered", "detail": "No host WireGuard public key is registered for this allocated tunnel. POST the public key to /api/v1/hypermesh/agent/tunnel/peer first."}` instead of a tunnel body. After the host POSTs its public key, GET is **200** and includes `peer_public_key`. After lease end the peer stays `allocated` with `lease_id: null`; expiry and stop detach the ticket without changing keys, address, or ack state. Agent and gateway readers accept this idle state, and the next lease reuses the peer. Deploy migration `0049_idle_tunnel_lease` before the service change: it allows null associations and clears allocated peers attached to ended, failed, or refunded leases within the same tenant. Rollback refuses `NOT NULL` while idle peers exist; it never fabricates lease IDs or deletes working peers. Path B fail / device revoke returns `status: revoked` and does not use that 409.

```http
POST /api/v1/hypermesh/agent/tunnel/peer
{"peer_public_key": "<host-generated>"}
```

```http
POST /api/v1/hypermesh/agent/tunnel/ack
{"applied": true}
```

Do not put tokens, keys, or prompts on the event bus or in result bodies.

## Signed lease ticket

Once a lease is paid, `lease_start` passed with a non-empty result `image_hash`, and the tunnel is acked, Spanopticon issues a compact Ed25519 ticket (`hm1.…`). The Fyber router (`products/hypermesh-gateway`, :8011) caches that ticket + `client_address` from `GET /api/v1/hypermesh/router/tickets` and verifies with `honor_ticket`. Chat is renter HTTPS → router → `http://<client_address>:8080/v1/chat/completions` over the standing WireGuard peer. After issue, `proxy_chat` does not call `get_lease` or any Spanopticon HTTP per completion. If the control plane is quiet, the router still honors the ticket until `exp`.

The ticket binds `lease_id`, device, assigned router, `client_address`, `status=active`, `exp`, and `purpose` (`renter` | `ir` | `service`). Purpose is a field on that ticket, not a Keycloak role. Existing tickets without the field default to `renter`. It is not a WireGuard key and the customer never sees a WG key. Plane signs with Ed25519 from the absolute mounted secret path `HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE`. The file contains a base64-encoded 32-byte seed delivered by the environment secret mechanism (Key Vault in hosted profiles). Inline signing keys and development fallback flags are rejected. Gateways receive only the public verification key.

Router pull is HTTPS with `hm_gw_`: `GET /router/tickets` (chat) and `GET /router/tunnels` (WG apply). POST/GET router credentials stay under `/internal`; GET never returns the raw secret. Verify with `hypermesh_service.ticket.verify_ticket` / `honor_ticket` — signature + exp + assigned router, plus a revoke set. Revoke on `lease_stop`, Path B fail, or expiry. Verification then fails (`409 instance not ready`).

Gateway run control is stored on the tenant's lease in Plane PostgreSQL.
`GET /api/v1/hypermesh/gateway/leases/{lease_id}/control` reads it.
`PUT` to the same path accepts one action: `pause`, `drain`, `resume`, or
`cancel`. Requests require a gateway credential scoped to the lease tenant.
An accepted change is visible to every gateway replica. This controls chat
admission for the lease. It does not change host selling state.


## Site machine token (Brewnix site path)

Operators mint a Spanopticon **machine/site token** bound to one `site_id`. Brewnix sites present `Authorization: Bearer <spanopticon-machine-site-token>` on later fyber.auditor / job doors. Prefix `hm_site_`. SHA-256 at rest. Revoke or optional expiry. Not `hm_gw_`, not host `device_secret`, not a renter portal API key (`purpose: service` stays for Spanopticon workers).

| Piece | Path |
|-------|------|
| Mint | `POST /api/v1/hypermesh/site-tokens` |
| List | `GET /api/v1/hypermesh/site-tokens` (no plaintext) |
| Verify | `GET /api/v1/hypermesh/site-tokens/me` + `hypermesh_service.site_auth.require_site_machine_token` |
| Revoke | `DELETE /api/v1/hypermesh/site-tokens/{id}` |
| Site owner | `GET /api/v1/hypermesh/sites/{site_id}`, `PUT /api/v1/hypermesh/sites/{site_id}/owner` (host support) |

Each site has an owner organization. Only it (or host support) mints and revokes the site's tokens and binds devices to it, and the site's tokens act only on its devices.

See [multi-plane-spine](docs/multi-plane-spine.md) (stub; SoT is Spanopticon), [site-machine-token-v0](docs/site-machine-token-v0.md), [fyber-auditor-v0](docs/fyber-auditor-v0.md), [privilege-grant-v0](docs/privilege-grant-v0.md), [brewnix-executor-bridge-v0](docs/brewnix-executor-bridge-v0.md), and [heartbeat-sell-state-v0](docs/heartbeat-sell-state-v0.md). Public auditor path: `/api/v1/auditor/v0/tickets`. Privilege grants: `/api/v1/grants/v0/grants`. Brewnix jobs: `POST/GET /api/v1/hypermesh/site/jobs` (`lease_stop` enqueue and site-scoped job reads). Live Host `sell_state`: `GET /api/v1/hypermesh/site/devices/{device_id}`. Device `site_id` is the enqueue / posture scope.

Alembic `0012_hypermesh` persists `hypermesh_*` including tickets/routers with tenant RLS. `0013_ticket_purpose` adds `purpose` on leases, tickets, and API keys (default `renter`). `0015_site_machine_tokens` and `0016_auditor_tickets` persist site tokens and fyber.auditor tickets. `0017_device_site_id` adds optional `site_id` on `hypermesh_devices`. `0018_plane_role` pins `host` | `router` | `plane` on devices (default host) and routers (default router). `0019_privilege_grants` persists `fyber.privilege_grant/v0`.

`POST /api/v1/hypermesh/renter/chat/completions` is not the chat path. It returns `409 instance not ready` and does not load the lease. Customer chat is the Fyber gateway / `chat.test.hyperme.sh`. The opt-in IR door is on that same router (`/v1/ir/chat/completions`). Receipts stay on the door. They are not `hypermesh.*` events.

## First paid motion

A renter in the Hypermesh marketplace tenant pays Checkout for catalog id `llama-3.1-8b-q4`. On `payment.succeeded.v3` the lease is `starting` on Fyber's AGX Orin 64GB (tunnel + `lease_start`). After tunnel ack and `lease_start` passed it becomes `active`. `POST …/leases/{id}/complete` records lease outcome facts. That is the 1.x exit for "Hypermesh can charge."

Path diagrams (enroll → USD card payment → active → router chat + trust map; cottage / smoke vs harden): [USD lease checkout](docs/agx64-enroll-lease-usd-v0.md).

Out of 1.x: public bot rental, shards, subnet, token, Kickstarter as a blocker, tenant-per-host.

## Run locally

```bash
docker compose up -d --build hypermesh-service

# Or with deps
docker compose up -d --build postgres hypermesh-service
```

- Health: http://localhost:8010/api/v1/health/
- OpenAPI / Swagger: http://localhost:8010/docs
- Gateway merge: `CPEDGE_HYPERMESH_SERVICE_URL`. Merged paths are `/_upstream/hypermesh/…`
- Gateway prefix: `/api/v1/hypermesh*` → :8010
- VM overlay binds `127.0.0.1:8010`

Without Docker:

```bash
cd products/hypermesh
uv run pytest -q
uv run python -m hypermesh_service.main
```

Set `HYPERMESH_PAYMENT_PROVIDER_URL` to the provider base URL. An empty value disables it. Existing deployments may continue to supply their explicitly configured `PAYMENT_SERVICE_URL` or `PAYMENT_SERVICE_BASE_URL`. Unit tests explicitly inject a fake payment client.

A lease is priced from its catalog cents (`loaded_hour_min_cents` or `hourly_rate_cents`, times reserved hours) and paid through USD card Checkout. The response stays offered and includes the hosted URL and payment status. Return URLs are configured by payment provider, never supplied by the renter.

Configure the hourly and per-token take in basis points using `HYPERMESH_TAKE_BPS_P1` and `HYPERMESH_TAKE_BPS_P2`. Both require an integer from 0 through 10000. Historical allocations retain their recorded rate.

Ticket signing requires `HYPERMESH_TICKET_ED25519_PRIVATE_KEY_FILE`; self-host configuration generates a local Docker secret. Gateway verifies local tickets with the public key. Gateways register their retained WireGuard public key at `POST /api/v1/hypermesh/gateway/wireguard`; Plane never generates or returns their private key. Migration retains public keys and peer addresses while clearing old private material. Conflicting gateway public identities require operator reconciliation and are never rotated implicitly.

### PostgreSQL connection budget

Set `HYPERMESH_DB_CONNECTION_BUDGET` to the maximum PostgreSQL connections for
one serving replica. Managed production requires an explicit value. Other
deployments default to 16. The runtime starts one worker and disables pool
overflow. Persistence, billing and event relays share the primary pool.

The minimum is nine connections for the primary pool, HTTP sessions,
heartbeat listener and publisher, accounting and violation enforcement.
The billing extension reserves one more for its inbox. Shared capacity and
the optional metrics outbox probe each reserve one when enabled. Request
admission leaves a connection for handlers that open their own transaction.
Include the
budget for every replica in both serving revisions in the database role limit.
The dedicated schema migration uses a separate one-connection pool.

## Tests

```bash
cd products/hypermesh && uv run pytest --cov=hypermesh_service --cov-report=term-missing -q

# Synthetic first-dollar + router-ticket / instance-ready (in-process ASGI)
make synthetic-hypermesh
# or: cd products/hypermesh && uv run pytest -m synthetic -q
```

HTTP tests disable DB middleware so they run without Docker.

## Known-host enroll and lease harness

`python -m hypermesh_service.lease_harness` runs the same doors a person uses. Password grant stays off. Passwords are `SPANOPTICON_TEST_LEASER_PASSWORD` and `SPANOPTICON_TEST_RENTER_PASSWORD` from the environment, not the command line. Prod enroll uses `SPANOPTICON_PROD_LEASER_PASSWORD` only when `HYPERMESH_PROD_API_BASE` is set. That base is empty here. There is no default prod API URL.

`host` preflights the box (`agx_preflight.py`) and fails closed before enroll. The same `KNOWN_HOSTS` list joins test and prod. There is no per-plane host filter. A later cut may pin a host to one plane. That split is not built. `--plane all` (the default) enrolls every plane that has an API base. Test is pinned. Prod stays off until `HYPERMESH_PROD_API_BASE` is set, and that does not fail the test enroll. The test VM overlay service `hypermesh-known-host-enroll` does not start on compose up. It sits behind the compose profile `known-host-enroll`. A manual run is `./scripts/compose-vm.sh --profile known-host-enroll up hypermesh-known-host-enroll`. The plane VM does not get an SSH key to hosts; hosts self-enroll with their device secret. Infra may still write plane URLs into `.env` from `config/hypermesh-known-hosts.yaml`.

Host, as `leaser` on [Get started](https://portal.test.hyperme.sh/dashboard/hypermesh/enroll) then [Enroll a box](https://portal.test.hyperme.sh/dashboard/hypermesh/host/enroll), and the install in host-enroll.md:

1. Authorization-code login, host grant, marketplace `switch-tenant`.
2. If `/var/lib/hypermesh/device.json` already has a device secret, leave `agent.env` and that file alone and only `systemctl enable --now hypermesh-agent`.
3. If the secret is missing, register the box (`POST /devices`, path_a from the public class) or mint a token with `{}` the way the enroll button does, then write `HYPERMESH_CONTROL_PLANE_URL`, `HYPERMESH_TENANT_ID`, `HYPERMESH_ENROLL_TOKEN`, `HYPERMESH_STATE_DIR`, and `HYPERMESH_GGUF_PATH`. `daemon-reload`, `enable --now`, restart.
4. Wait until the desk would show the box enrolled and heartbeating `selling`, then until `llama-3.1-8b-q4` has an approved runtime tag and a tokens-per-second value from the cert bench.

The script does not flash the box, install Docker, or build `hypermesh-agent`. Those steps stay in host-enroll.md and must already be done. Preflight confirms the AGX image (L4T R39.2.1, CUDA 13.2.1, kernel 6.8, Ubuntu 24.04.5, 30W, headless `multi-user.target`) before enroll. The agent still runs certification after enroll.

Renter, as `renter` on Checkout for `llama-3.1-8b-q4`:

1. Authorization-code login, renter grant, marketplace `switch-tenant`.
2. The public catalog row must be certified and have an approved runtime tag and a sustained tokens-per-second rate. Otherwise the script stops.
3. The box must be on `GET /renter/hosts?catalog_id=llama-3.1-8b-q4`.
4. `POST /leases` uses the Start Checkout body: `p2_loaded_model`, `purpose=renter`, `renter_user_id` from `GET /api/v1/account/me`, that `device_id`, and the portal return and `?canceled=1` URLs. A catalog `price_id` is sent when the row has one.
5. The returned Checkout URL is paid through the configured sandbox provider. A live key is refused.
6. The receipt is `starting` or `active`, the same statuses the return page shows after cash-in.

`host` with no device id enrolls `KNOWN_HOSTS` in `seed.py` (the same rows as `KNOWN_TEST_HOSTS`). Today that is AGX64-1 (`FYBER-AGX-ORIN-64-001`) on both planes. A box with no heartbeat on this deployment drops a leftover `device.json` and enrolls again. The SSH target is `HYPERMESH_HOST_TARGET_<SERIAL>` when that variable is already in the environment. This repo does not invent one. `lease` pays Checkout on the inventory AGX and stays on the test plane.

```bash
cd products/hypermesh
uv run python -m hypermesh_service.lease_harness lease
```


### Public pricing transparency

`GET /api/v1/hypermesh/pricing/transparency` exposes the active ruleset's public
summary and persisted flags for public marketplace pools. It needs no key and
does not expose tenant orders, costs, or host identities. See
[the response and failure contract](docs/pricing-transparency.md).


### Certification badges

Public and renter catalog reads list only certified models, including
the seeded Llama 8B models. Pending soaks and candidate drafts remain
internal. An empty list means no eligible models have passed yet.
HTTP 503 with `catalog not benchable` means no public class has a usable
candidate. See [fleet revisions](../../docs/features/host-setup.md).

Host views expose `path_b_state`. Renter badges use the certified boolean.
Selling posture and live lease occupancy determine which certified hosts can
accept placements.

### Catalog lab assignments

Automatic catalog qualification reserves an idle dedicated lab host by writing
its pull and Path B jobs together. Plane checks the lab designation, certification,
disk and existing work before assigning the jobs. Assignment creates neither a
renter payment nor a lease stop. An operator testing a Fyber-owned selling host
uses an ordinary renter lease. Idle compact certification continues independently.


### Host eligibility inputs and empty chooser diagnostics

The renter chooser refreshes persisted hardware classes, catalog rows,
certification jobs, and leases before evaluating hosts. Device rows and disk
health already reload from persistence. Catalog and standing-lease reads used
by the gateway smoke also refresh these inputs. Existing listing caches can
delay visibility until their configured TTL (at most 15 seconds); startup
snapshots must not keep a repaired host excluded indefinitely.

| Input | Authority | Missing or blocked behavior |
|---|---|---|
| Device identity, role, enrollment, model-host type | Plane device record and authenticated enrollment | Host is excluded |
| Selling posture and owner closure | Plane device record | Paused or draining hosts are excluded |
| Certification and pending compact-cert jobs | Stored certification results and job state | Uncertified hosts and pending compact-cert are excluded |
| Recent heartbeat | Authenticated host heartbeat | Stale hosts are excluded |
| Model size and class memory | Application catalog and hardware-class records | Unknown size, missing class, or insufficient memory fails closed |
| Disk free space and optional evictable cache | Authenticated host health report | Missing free space or insufficient capacity fails closed |
| Existing paid, starting, or active lease | Plane lease records | Occupied hosts are excluded from the chooser |

A model already loaded green on an enrolled, certified host uses the existing
loaded-model path. Cold placement additionally checks class memory and disk
capacity. These runtime facts do not belong in a static infra host list.

When a selection is empty, the service log emits
`renter host eligibility empty` with tenant, catalog, and device IDs mapped
to their first exclusion reason. This identifies missing catalog size,
missing disk telemetry, insufficient class memory, stale heartbeat, pending
certification, owner closure, enrollment, or a live lease. Reasons stay server-side;
the renter response remains the same limited host projection.

The seeded llama size and null-only startup backfill are
`4_920_739_232` bytes. Filling that metadata does not enroll, certify, unpause,
or create disk telemetry for a host. Repair the named input at its authority;
do not seed a fake green state or bypass the placement gates. A failed database
read raises an error instead of reporting an empty eligible-host list.

## Automatic installation registration

The [registration protocol and roadmap status](docs/host-registration.md) cover
owner-bound native requests, explicit dashboard approval, and transactional,
retry-safe device creation. Installer orchestration and activation remain pending.

The explicit pre-activation heartbeat API and its retry/commit contract are documented in [host registration](docs/host-registration.md#completed-explicit-one-shot-onboarding-heartbeat). It records one observation without activating a host or changing selling state.


### Certification workload dispatch identity (2026-10-01)

Authenticated `GET /agent/jobs` adds `file_hash`, `size_bytes`, and `backend`
to catalog-scoped certification jobs, using a refreshed tenant catalog row that
matches the device class. An approved runtime tag assigned to the job remains in
force. Otherwise dispatch uses the current approved catalog tag. Model content
hashes remain separate. Missing metadata stays absent so Host fails closed.
`lab_pull` retains its content digest and receives the catalog size; unscoped
legacy telemetry jobs are unchanged. No schema migration is needed: these are
additive dispatch response fields, not persisted job evidence.

The matching host change verifies model bytes around execution, measures the
requested catalog alias in the selected NVIDIA container, and requires cleanup
before scoring. Roll out this plane extension before that host release. Seed
catalogs with no verified model hash require reviewed metadata before they can
pass the new host gate. This does not implement the installer certification
transition, full-context testing, or an immutable per-run AIuditor attestation;
those remain on the host roadmap.


## Verified owner account closure

Plane stops new placements on enrolled hosts bound to the verified closing
account. Running leases, runtime records and standing host peers remain in place
during the drain. Existing renter ticket revocation and pending registration
denial still apply. Plane de-enrolls each host after contracted work ends and
retries unfinished retirement using the normal device retirement path.

## Inactive host certification and guarded activation

The registered-device onboarding API now freezes a reviewed single-model NVIDIA
certification manifest and commits one immutable result per run. See the host
repository's `docs/authenticated-certification.md` for the installation procedure.
Deploy migration `0053_onboarding_runs` and this API before the matching host CLI.

- Configure the authenticated AIuditor suite/envelope for each tenant/class.
  Exactly one `pack-v1` or `thin-v1` member is currently supported. The envelope
  must include a reviewed SHA-256, NVIDIA runtime, context and measured rate.
- Existing catalog size/hash/runtime/image digest/context must agree with that
  program. Configure `onboarding_source_ref` using internal-token authenticated
  `PUT /api/v1/hypermesh/internal/onboarding-models/{catalog_id}`, tenant header,
  and `{"source_ref":"PUBLISHER/REPO@40_HEX_COMMIT/path/model.gguf"}`.
  This is a platform-reviewed source, not an arbitrary host URL. Mutable revisions
  and unapproved publishers are rejected. No seed values are fabricated.
- Device-secret POST endpoints under `agent/onboarding/certification/` are
  `plan`, `result`, and `activation`. Edge forwards only those exact POST paths;
  the service validates registration, tenant, key, retirement and bans itself.
- Each 24-hour run stores its manifest/hash, immutable evidence, outcome and
  optional legacy activation/maintenance owner approval in tenant-RLS-protected `hypermesh_onboarding_runs`.
  Results atomically update Path B. Identical retries return the saved result;
  different evidence for a completed run is rejected. Failed certification
  suspends Path B. A fresh reviewed run can reset only the suspension of that
  same failed inactive run; unrelated suspensions still require operator resolution.
- Initial `POST /agent/onboarding/certification/activation` uses the saved device
  credential and completed owner-approved registration; no second browser login
  or `approve-activation` call is required. Enrollment records the resolved owner
  membership so email-only memberships can be rechecked without a browser token.
  The original membership must remain active, unbanned and in the host group.
  The legacy `POST /host-onboarding/approve-activation` remains compatible with
  older installers. Maintenance `approve-resume` still requires fresh original-owner
  approval and is separate from initial activation.
  Activation rechecks current program/catalog pins, accepted intake, ownership,
  pause/hold/job/lease state and evidence, then grants a startup permit for at most two minutes and never beyond run expiry.
  It never enables selling. The host starts with an indefinite paused posture.

This bridges inactive installation and the agent job loop without a synthetic
benchmark or manually created activation marker. Its short rate/context evidence
is not sustained benchmarking or remote hardware attestation. New ARM NPU, HIP,
Metal and multi-workload certification remain separate milestones. Physical AGX
acceptance and reviewed deployment catalog/program configuration remain required.


### Public first-install releases

Unauthenticated GET `/api/v1/hypermesh/public/host-releases/{test|prod}` returns
the published channel identity (version, build, commit, release_id), or 204
when unpublished. Both signed Linux installer architectures must be present.
GET `/{channel}/{release_id}/{artifact}` under that prefix redirects only
allowlisted release artifacts to a short-lived read-only storage URL. No
device credential is required before enrollment. Mutation/device routes remain
authenticated; indexes contain no SAS, tenant or device fields.

Storage uses the existing managed identity and update account/container settings.
Only channel indexes and immutable release.json may be read through the storage
adapter; no arbitrary blob read endpoint is exposed. The website supplies its
independently reviewed bootstrap trust. Clients must verify signed checksums,
release identity and minimum build; an HTTPS redirect is not a signature check.
Missing/malformed storage fails closed. Deploy this API before enabling the
website first-install selector. Production remains unavailable until promoted.


### Maintenance resume

POST `/host-onboarding/approve-resume` under the Hypermesh API requires the
original active owner. Device-authenticated POST
`/agent/onboarding/certification/resume` revalidates the current green
certification, frozen model/program pins, evidence, accepted intake and no
holds/jobs/leases. Owner approval must be no older than ten minutes; the permit
lasts at most two minutes. This permits maintenance after the acquisition plan's
24-hour window without weakening first-activation expiry. The host must explicitly
recognize `maintenance_resume`; no endpoint enables selling.

Edge-only changes now select the edge pytest suite. Hypermesh changes select its
family/e2e suites; combined changes take their union. Shared test-policy changes
still run the full workspace once to validate that policy.

### Host release storage transport

Host release discovery and downloads use Azure's async identity/blob clients.
The production dependency set includes `aiohttp`; the Azure SDK packages alone
do not install this transport. CI and the service image build run
`scripts/check-release-transport.py` after a no-dev dependency sync to construct
the actual storage clients and open a local transport session without contacting
Azure. Missing transport dependencies must fail the build instead of becoming
`agent update blob read failed: ImportError` and a public download HTTP 503.

### Guided host installation metadata

`GET /api/v1/hypermesh/public/host-installation` returns schema 1, the public
marketplace `tenant_id`, and the deployment's HTTPS OIDC `issuer`. It is an
anonymous, read-only configuration endpoint; no user identity, credentials or
registration authority are returned. Invalid/non-HTTPS issuer configuration
returns 503. The guided host installer compares the returned issuer with the
network explicitly selected by the owner before device authorization. Software
release channel and account network remain independent. Deploy this endpoint
before publishing the guided installer and website instructions.

## Host management context

`GET /api/v1/hypermesh/host-management/context` returns the browser session's
tenant, subject and durable host organization after the same active membership,
host group and ban checks as host registration. The response is not cacheable.
payment provider uses it for payout enrollment authorization; no submitted
organization or wallet proof grants host authority. Installer and smoke credentials
are rejected. This additive HTTP interface is Hypermesh package 0.2.0; hm1/v=1 and
control-plane contract versions remain unchanged.


A program operator's benchmark publication also accepts pending hardware intake
for that exact registered host. No second intake decision is required. Initial
activation can reconcile an older published approval after validating current
registration, certification and program state; rejected intake and retired hosts
are never revived. Workload activation and selling remain separate from the
management service's required ability to resume onboarding after reboot.

### Durable host authentication

[Host machine identity v1](docs/host-machine-identity.md) replaces the enrollment
bearer for registered hosts with a host-owned signing key and ten-minute tokens.
It supports automatic renewal, overlapping key rotation and lost-response
recovery without keeping the owner's OAuth session. Deploy migration
`hypermesh_0055_machine_identity` and the edge identity routes before enabling
the companion host build. Identity does not bypass intake, certification or
selling gates.

The [protection approval registry and durable lease-policy contract](docs/protection-registry-v1.md) documents the dedicated independent-review API, migration, expiry/revocation and remaining live-verifier work. Protected placement remains unavailable.


### Owner contract association

Checkout resolves `contract_id` through AIuditor's existing
`POST /api/v1/aiuditor/contracts/fulfill`. Hypermesh verifies the acknowledged
contract's tenant, lease, requested contract ID, renter/host parties, meters,
provider rail, signed state and unexpired timezone-aware grant before saving an
offer. The UUID is opaque: no AIuditor SQL join or foreign key is introduced.
`AIUDITOR_SERVICE_URL` and `AIUDITOR_INTERNAL_TOKEN` are required for this hop;
missing configuration fails closed. Fake clients require an explicit test
injection and are not selected by empty production configuration.

The owner serializes lease replay and named-contract binding across replicas.
Its transaction commits draft/sign/bind together; failed signing rolls back the
draft. A lost response can replay the same tenant/lease and recover the same
signed contract. Changed parties, duration, meters or auto-contract terms are
refused. The owner commit and Hypermesh offer are separate transactions; an
owner reservation may outlive a failed offer and does not itself start a lease.
Migration `hypermesh_0065_contract_until` retains the owner-acknowledged expiry
in a nullable internal column. Ticket expiry is capped to that deadline on
activation/renewal and after reload. Missing or expired authority issues no new
renter ticket; incomplete legacy test offers need fresh owner acknowledgment.
Catalog allocations use the authenticated renter and propagate optional
`contract_meters` to fulfillment. Draft creation cannot claim a lease ID.
IR operator grants keep their existing separate authority and bounded expiry.
hm1/v=1, control-plane 0.8.0 and shared source contracts 0.20.0 stay unchanged.


Renewal cannot extend the effective window beyond existing owner/operator
authority: insufficient or expired authority returns 409 before changing
hours, tickets or audit. Readiness resolves the same owner configuration even
without ASGI lifespan. Rejected paid activations follow failure settlement with
zero delivered time, retaining the failure timestamp and stop/revocation for
retry if the payment owner is unavailable. Activation checks the live deadline
under the PostgreSQL lease-row lock after asynchronous authorization, and must
issue a valid ticket before recording or publishing a started lease.

### Receipt provenance

`GET /api/v1/hypermesh/leases/{lease_id}/receipt-provenance` uses the same
matched-tenant read authorization as the lease. It returns only the lease/payment
binding and the versions saved when that offer was priced. `lease-fixed-hour/v1`
is the actual fixed-hour multiplication rule used by this lease path; it does
not name the independent pool-price engine's currently active ruleset.
`catalog-throughput/v1:<sha256>` identifies the selected catalog throughput
mapping, including artifact/runtime/context and class identity. It is saved
before host-selection awaits and survives offer replay, catalog changes and
PostgreSQL reload through `hypermesh_0066_receipt_versions`.
Caller-owned failed or expired claims with a stable request hash retain their
versions as failed, unbound rows. They do not hold the host; an exact matching
retry reuses their original versions, even after a lost payment response.
The evidence remains persisted through validation and placement; replacement
compares the original generation and request hash under the owner locks and
updates the claim atomically. A failed or competing retry cannot erase it.
Generation, tenant and payment-binding checks preserve replacement/committed
claims during cleanup.

Hardware leases do not use a model throughput mapping. Missing historical
provenance stays null; missing throughput observations do not acquire a made-up
version. The portal labels those cases explicitly. A receipt used for Phase B
acceptance must contain actual recorded versions on the deployed revision.

### Gateway smoke through sandbox deposits

The gateway-smoke workflow has explicit `lease_mode=deposit` and
`lease_mode=deposit-failure` dispatch choices. The same choices are available as
`HYPERMESH_SMOKE_LEASE`; workflow-triggered runs may select the environment
variable of that name. The default remains `auto` until provider acceptance.
The existing `standing` and `usdc` modes remain available; deposit modes never
fall back to standing leases or test credit, including a lease-create conflict.

An unresolved offered lease on that host, even for another catalog, blocks a
new deposit attempt until it is reconciled. Offers on other hosts do not block.
To reconcile a known unpaid offer, explicitly dispatch with `withdraw_offer=<UUID>`
(or set `HYPERMESH_SMOKE_WITHDRAW_OFFER`) and a deposit mode. The test-only helper
checks that exact lease's tenant, renter and selected host, then uses the same
renter credential on the existing close API and confirms withdrawal with an owner
read, then exits without a new lease, payment, wallet binding or gateway journey.
The API's atomic unpaid-offer guard rejects a concurrent
payment. It never obtains operator privileges or closes paid/active reservations.
An uncertain reply must reconcile to a completed withdrawal or the run stops.
The input defaults empty and automatic runs do not withdraw existing offers.

For a saved deposit with an uncertain creation reply, dispatch `lease_mode=deposit`
with `reconcile_deposit_lease=<lease UUID>` and leave `withdraw_offer` empty. The
helper checks the same renter/tenant/host and offered lease, then requires the
payment owner's GET to confirm an existing immutable checkpoint before retrying
POST on its original billing record. It never creates a lease, adopts an intent
from a search result, simulates funds or runs chat. A final owner read must match
the saved lease, payment and amount. Artifacts use `run_kind=deposit_reconciliation`
and `gateway_journey_passed=false`; they cannot count as positive gateway runs.

Both deposit modes require a fresh matching offered lease on the discovered,
eligible smoke host, provider sandbox access, the smoke actor's verified wallet
bound through Auth, and the independently enabled payment-owner sandbox creation
and simulation switches. The workflow receives no wallet assertion or provider
credential. Any required frozen tax payable must be prepared through the payment
owner; the smoke does not invent a billing address or bypass tax gates. Missing
configuration or wallet evidence fails explicitly.

The smoke opens the durable deposit, requests the chosen helper outcome and
polls both payment-owner status and the matching lease. Payment, lease, device,
catalog, currency/network/token and amount bindings are checked. Provider reporting
success is insufficient: the normal gateway stream/key/revocation checks run only
after committed billing success and an active lease. Uncertain commands retry
the same billing endpoint/outcome; polling failure leaves the lease open for
reconciliation. No automatic close or replacement payment is attempted.

`deposit-failure` requires authoritative failure plus an unpaid/no-start window
(default 60 seconds) and a final lease-audit check rejecting any historical
paid/starting/active/refunded transition. It never mints a renter key or sends
chat. Evidence labels it `failed_deposit_no_start`, with
`gateway_journey_passed=false`; it cannot count as one of the three positive
gateway journeys. The safe projection omits billing/provider IDs, deposit/payer
addresses, credentials and raw provider bodies. `HYPERMESH_SMOKE_DEPOSIT_WAIT_S`
(default 300, range 15–1800) and `HYPERMESH_SMOKE_DEPOSIT_NO_START_S` (default 60,
range 15–600) bound observation. The actual deadline is also capped by the
smoke session's remaining owner-reported lifetime: its clock starts before the
OIDC exchange and includes host selection, commands and retries. Success
reserves 510 seconds for key mint, gateway probes, a full stream and cleanup.
Pre-revocation gateway requests, readiness lease reads and readiness sleeps stop
150 seconds before session expiry so key revocation retains its budget.
Revocation confirmation uses its own polling budget after the key is deleted. The negative probe reserves 30 seconds. Requests use the remaining budget as their timeout; no request is sent
after the deadline. An insufficient remaining success/failure observation budget
refuses before lease creation (including its 15-second request budget) and is
checked again before a deposit command. The failure window plus 15 seconds of headroom must fit the polling window
(e.g. a 60-second no-start window requires a wait of at least 75 seconds).
Every payment amount and observed lease price must match the fresh offer
`gross_cents`; missing, malformed or changed prices fail closed.

Local fixtures prove these decisions, not preview access or deployed acceptance.
Retain test credit until the deposit smoke runs for the same revision are recorded, then remove
it with disabled-path proof. Deployment recovery is handled separately.

Deposit smoke runs require the test-environment secret
`HYPERMESH_SMOKE_WALLET_PRIVATE_KEY`. The workflow uses this dedicated sandbox
signer only for `deposit` and `deposit-failure`. Before creating any lease, it
reads the identified Auth person and wallet binding. A missing binding is created
through Auth's existing single-use SIWE nonce and signature flow, then read back;
a different existing binding is refused. The signer accepts only the test API,
portal signing origin, wallet-binding purpose and Base Sepolia challenge. It
signs no transaction and sends no funds. Its key, signature, nonce and wallet
address are excluded from evidence. Existing non-deposit modes need no wallet
secret. The test Auth service needs the portal SIWE origin and a Base Sepolia RPC
for authoritative wallet verification; this does not change the deposit provider's
Base/USDC network or enable live payments.


### Current ownership for payout control proof

`POST /api/v1/hypermesh/host-management/ownership` is an internal-only, no-store
read for payment provider, protected by the existing `X-Internal-Token` and explicit
tenant context. It resolves the requested subject through durable subject-linked
membership, active tenant/host group, bans and the subject's host-organization
binding. There is no email fallback; browser credentials alone cannot call it.
The response supplies current subject/member/tenant/org identity and observation
time. payment provider binds this to its own preserved enrollment attempt/account,
then rechecks the same subject and member before using a collector receipt. This
read does not attest provider dashboard permissions or authorize a payout.

### Native sandbox payer-mismatch no-start probe

Explicit `lease_mode=deposit-mismatch` uses the existing owner-authorized sandbox
helper and a fresh paid intent from a different helper wallet. It waits for signed
webhook quarantine, observes no activation for 60 seconds and checks the lease
audit. It never mints a renter key, calls chat or counts toward the gateway streak.
The artifact retains the committed mismatch routing reason. Refund completion and
repeated-mismatch operator routing remain separate evidence requirements.
Run deliberate mismatch tests after positive journeys: normal person-wide cooldown,
refund caps and repeated-mismatch admission controls apply to the smoke actor.
No provider credential or additional account is needed in the workflow.

For a resumable three-capture check, explicitly set workflow input
`mismatch_sequence=true`, retain `lease_mode=deposit-mismatch`, and pin
`expect_revision` to the deployed Payment and Hypermesh revision. Give each next
invocation the previous successful `previous_mismatch_run` ID after the reported
`not_before` time. The driver lives in `scripts/phase_b_mismatch_sequence.py`,
outside the production package. It checks real frozen counter/reservation facts,
allows only previously verified negative offers, and stops before OIDC on an
early retry. No test-control limit is changed and no new account is provisioned.
All three captures must belong to one UTC policy day. If the remaining cooldown
crosses midnight, the driver returns `utc_policy_day_changed` before authenticating
or creating another attempt. On the new UTC day, reconcile existing offers and
restart with `previous_mismatch_run` empty; retain the old artifacts separately.

For a paid deposit that has finished its real reserved window, use the separate
main-only `complete_lease=<exact-id>` dispatch with a pinned `expect_revision`.
The [completion runbook](../../docs/phase-b-lease-inspection.md#complete-a-paid-deposits-full-reserved-window)
describes the bounded renter-authorized action and retained request/result.
An early call reports the real deadline and exits; it never sleeps or prorates
through operator close. Provider collection and acceptance remain separate.


### Multi-platform host release payloads

The anonymous immutable-release download route permits exactly version-bound
Linux ARM64/AMD64 and Darwin ARM64 agent/installer filenames, plus the signed
`platforms.json` matrix. Intel macOS and arbitrary files remain excluded.
Existing Linux-only release discovery and the requirement for signature/hash
verification on the host remain unchanged. This adds artifact delivery, not
hardware qualification, a new workload backend enum, or permission to sell.
Deploy this proxy change before publishing host releases that select Darwin
artifacts through public release discovery.

### Enrollment guard runtime rechecks

Every running replica rechecks database enrollment durability at
`HYPERMESH_GUARD_RECHECK_S` (30 seconds by default), whether currently healthy or
blocked. A later wipe that removes enrolled hosts while the external marker
still records them blocks normal traffic at the next completed check. Health,
version and metrics remain available. The same marker lock serializes checks
with enrollment and deliberate de-enrollment marker updates. A successful check
can recover a blocked replica; it does not stop future checks. Shutdown stops
the recheck task. Keep the explicit empty-database bootstrap override limited
to intentional bootstrap, since it bypasses the guard.

Periodic snapshots use an isolated SQL aggregate and never reload the request
store's device cache. While blocked, the authenticated de-enrollment endpoint
permits marker-repair retries only for an already archived, unenrolled host with
no device secret and a count-loss guard result. Tenant and host-owner/support
checks still apply. Missing hosts, new retirements and ordinary requests remain
unavailable. A successful repair waits for the next periodic snapshot to unblock
traffic; it never clears the guard directly.

Blocked retirement retries must also confirm credential revocation at every
configured authority before repairing the marker or returning success. Partial
revocation keeps returning 503 with the marker unchanged, even if local retirement
has already committed.


### Background work during durability blocks

The enrollment guard also pauses payment consumers and background writers.
While blocked, PostgreSQL payment polling does not register, backfill or claim
new deliveries. A guard-interrupted delivery is never acknowledged or treated
as a failed payment attempt. The event owner releases only this worker's claim
back to pending and restores that attempt, including on the final retry. This
durable delivery bookkeeping prevents expiry from dead-lettering the payment;
ordinary handlers and background business writes remain paused. Service
Bus stops receiving batches, and abandons any already received delivery whose
dispatch or completion encounters a block. Successful handlers retain their
existing idempotent replay behavior.

Fleet health, offline-lease sweeps, pricing rounds, safety retention and the
registration event relay wait for guard recovery before starting another work
cycle. Registration forwarding checks before each row and leaves the delivery
marker pending if a block appears during publish. Timer waits stop promptly on
shutdown; consumers retain their existing cancellation and delivery recovery.

### Processing-fee pricing policy

Configure estimated processing costs in basis points with `HYPERMESH_STABLECOIN_PROCESSING_BPS` (0–9999). The estimate defaults to zero. An explicit cost-row observation takes precedence. Plane freezes the estimate on the lease and preserves its original value through refunds. The configured provider owns its actual fees, tax and payouts.

### Payment-owner terminal refund correction

The internal billing owner exposes `POST /refund-correction` under
`/api/v1/hypermesh/internal/billing`, with the existing internal credential and
tenant boundary. payment provider supplies a lease, billing record, host
organization, operation UUID and expected original gross charge. The owner
requires a matching terminal lease, atomically removes its allocation and sets
the charge to zero/refunded, and appends a deterministic scoped audit. Replays
must match that audit and resulting financial state. Original lease timestamps
are preserved. The owning replica refreshes its lease, payout and audit views.
This additive owner command uses the existing shared HTTP transport; it does not
change the hm1/v=1 protocol or grant refund authority to browser callers.

### Frozen lease fee terms

New offers persist the configured planning-policy snapshot on the provisional
lease before calling the payment service. Stable request recovery retains the
original snapshot, including an unknown legacy value, across restarts and rate
changes. The additive owner migration leaves existing leases unknown (`NULL`);
it does not invent historical terms. This internal snapshot is excluded from
the HTTP lease document.

These are planning terms, not observed processor charges or proof of the payment
rail. Settlement still needs explicit rail/captured-amount binding and retained
refund-cost accounting before replacing the zero-cut payout projection. Reserve planning remains open.

Compact-cert dispatch includes `certification_context_tokens` from the matching catalog entry. Supporting hosts run that window in one slot and perform the same full-window warmup as native lab qualification before the timed chat probe. A chat-only probe without that full-window setup is not comparable to the lab decode baseline; existing throughput and thermal admission bands remain enforced. Older hosts may ignore the additive dispatch field and still fail the band check.

### Owner authority availability

Host operations fail with HTTP 503 when their tenant, membership, or ban
authority is unavailable. Configure `HOST_IDENTITY_OWNER_URL` and
`HOST_IDENTITY_OWNER_TOKEN_FILE` to reach the host identity owner's
`POST /api/v1/internal/host-authority` endpoint. Membership requests include
the verified subject. Ban requests carry the tenant and the relevant user,
group, and device IDs. A current owner decision is required for ban checks,
including private model upload authorization.
Use a verified HTTPS origin. Set `USER_AUTHORITY_CA_FILE` if the authority
uses a private CA.

Owner schema upgrades preserve `0001.sql` and its original recorded digest.
Startup applies `0002.sql` and records its digest atomically under the schema
lock. Both SQL files must be supplied in the image-local owner-schema directory;
runtime wheels do not contain migration resources.

### Plane peer handshake

Run `python -m hypermesh_service.peer_handshake listen --plane plane.json --cert node.pem --key node.key --ca peer-ca.pem`
to listen on loopback port 8443. Set `--bind` and `--port` for the intended private interface. Use the same arguments with `connect` on the calling plane. Supply a rendered plane declaration on both ends, a private Ed25519 key with its CA-issued TLS certificate, and the intended peer CA bundle. The responder certificate must match its configured HTTPS hostname. Configure reciprocal public-key pins.

The v1 endpoint requires TLS 1.3 client and server authentication. It checks the certificate public key against the configured peer and compares network, tenant, overlay, environment, repository, release line and protocol. Both endpoints must advertise `peer.handshake`. Only mutually supported capabilities are returned. This exchange establishes discovery on the current TLS connection. It issues no bearer credential or permission to lease, route workloads, or spend.

## Existing-host lab designation

Native enrollment creates an ordinary `lab=false` host. Publishing an initial
lab baseline or passing native host certification does not change that role.
After actual certification, an interactive network administrator can explicitly
PUT `/api/v1/hypermesh/host-certification/devices/{device_id}/lab` with
`request_id`, `expected_lab`, `lab` and a short `reason`. The caller must use a
frontend network-scoped session with interactive authentication and current
User-owned approval authority. Org admins, provider/device credentials, raw
internal tokens and service exchanges cannot designate lab hosts.

The operation locks the existing device and refuses active selling, holds,
loaded models, pending jobs/onboarding or private validation, and live leases.
Enabling lab status requires current green certification; it does not create a
measurement, change certification, enroll another identity or start a host.
The flag and immutable actor/reason receipt commit together. An identical
request retry rechecks caller authority and returns the first receipt; changed
facts or a superseded designation refuse. Removing lab designation uses the
same explicit audited contract and idle-host checks. A host owner still controls
selling independently. The new owner migration is `0007_lab_host_designations`.

Uploaded-model admission assignments inherit the immutable runtime image and
context window from the reviewed class reference. The upload supplies its own
immutable source, file hash and size; it cannot select an executable runtime.
Those values are frozen together before the pull/soak is queued and dispatched
from that binding even if catalog policy changes afterward. Missing or mutable
pins refuse before any new catalog row, job or host window. An admission hold
is still resolved only through AIuditor's named human verdict contract.

### Scoped API-key registry and renter organization

`API_KEYS_FINGERPRINT_TOKEN_FILE` selects a dedicated private file credential for
fingerprint registration/revocation and mapped-lease reads. Once configured, the
broad settlement credential is refused on those doors; the registry credential
cannot authorize settlement or intake. The private key-registry capabilities
endpoint reports protocol version 1. Existing callers remain compatible until
the deployment owner enables the purpose credential.

The verified current User billing context supplies `renter_organization_id` on a
new lease. Owner migration 0010 adds its nullable persistence column; old rows
retain unknown organization scope. Idempotent offer requests bind this verified
organization, and Gateway ticket pulls carry it so a scoped key cannot use a
paid ticket from another organization. The value is never accepted from caller
headers or the lease request body. Service revisions may advance independently.

### Neutral lease accounting (v0)

New operator-managed deployments default to `ACCOUNTING_BACKEND=internal`. This uses
`controlplane-accounting` and durable PostgreSQL quotas, scoped to the authenticated
tenant and renter. `ACCOUNTING_DATABASE_URL` defaults to the Plane database URL;
use the provisioned owner schema containing `accounting_scope_state`. `none` is
an explicit lab mode and retains authentication and
scope checks. `http` requires `ACCOUNTING_URL` and `ACCOUNTING_TOKEN`; failure never
falls back to another backend.

Operators grant quota through `POST /api/v1/hypermesh/accounting/grants`. Send
a human tenant-session JWT as `Authorization: Bearer`, a matching
`X-Tenant-ID`, and an `Idempotency-Key`. The session must carry
`operator:resolve`. The body is
`{"scope":{"kind":"user","id":"<uuid>"},"quantity":{"amount":3600000,"unit":"milliseconds"},"reason":"Initial quota"}`.
Use `organization` for an organization balance. Amounts are JSON integers from
zero through the signed 64-bit maximum. The reason must contain text.

Success returns the accounting `Balance`. The same key and body in a tenant
return the original result. A different body for the same key, or selecting
`none` or `http`, returns 409. An invalid or missing session returns 401.
A renter, service credential, API key, missing permission or tenant mismatch
returns 403. Invalid request fields and cumulative overflow return 422.
If the store is unavailable, retry the 503 with the original key and request.

The grant audit table in migration `0039.sql` lives in the same Plane database
as the internal ledger. Schema startup applies it to the provisioned ledger
selected by `ACCOUNTING_DATABASE_URL` when that setting overrides the default.
The operator audit row, quota update, and replay result commit together.
Lease accounting uses its consumer-only backend.

An offer requires a stable `request_id`, reserves `reserved_hours * 3600000`
integer milliseconds and stores an opaque `accounting_ref`. Validated delivered
time is committed once, unused capacity is released, and `lease.wall_time` usage
is recorded with stable operation keys. Renewal requires a new allocation.
Plane configures a 32-day internal reservation window to cover its 30-day maximum
lease plus recovery time. A remote owner must advertise sufficient expiry; Plane
refuses shorter reservations and releases them. Operators can explicitly set
`ACCOUNTING_RESERVATION_TTL_SECONDS`, subject to the accounting owner's bounds.

The additive migration retains legacy billing IDs and the `paid` wire status.
New clients may read `funding_state` and `accounting_quantity`. Plane computes failure settlement and sends the
settled USD outcome to the configured provider. The private payment service
implements Stripe Connect. Keep the original accounting backend available until
its outstanding allocations are settled or cancelled.

An uncertain reserve response leaves the offer intent available for replay with
the same request, or renter cancellation. A stop stores its time before backend
calls, so retry commits the same quantity. Provider, database, and real owner
composition checks belong to the central scheduled nightly batch. PR checks use
unit and contract tests with named doubles; nightly failures become new issues.

The neutral package is not vendored. `hypermesh-service` depends on the public
`hyperme-sh/controlplane-accounting` repository at a pinned commit, so the container
build fetches it without credentials. Plane's
owner preparation archive holds only the wheels Plane builds from its uv
workspace, `hypermesh-service` and `host-binding-store`.

### Organization lease quotas

New neutral leases with fresh User-owned renter organization authority persist
`org:<backend>` before quota allocation. Their quota principal is `org:<UUID>`;
lease ownership and audit identity remain the human renter. Historical neutral
leases retain their original actor mode even if they carry organization metadata.
Request replay cannot switch the organization. Exact reservation entitlements and
the negotiated reference capability are required before organization work starts.

The additive 0014 feature migration preserves the existing base and feature
identities, extends the binding constraint, rejects scope retargeting and requires
an organization-compatible writer for organization rows. Older workers refuse
those modes; they continue handling historical actor leases. Cancellation and
restart settlement use the saved binding. Scheduled CI covers organization leases against SQL.

Owner event writes accompany explicit device, lease, and job transitions in the
same persistence transaction. A failed outbox insert rolls back the state write;
retrying a business transition preserves its event ID. Ordinary projection
updates and cache refreshes do not publish events. Registration and accounting
outcomes retain their existing transaction-bound outbox writers. Committed rows
use the shared HTTP relay; there is no outgoing Service Bus publisher.

Unit contracts inject commit and insert failures. PostgreSQL cases live in the
scheduled Plane owner suite and do not gate PR merges.

For hosted event delivery, configure `HYPERMESH_EVENTS_INGEST_URL` with the
Events inbox HTTPS endpoint (`/events`) and mount a token registered to producer
`hypermesh` through
`HYPERMESH_EVENTS_PRODUCER_TOKEN_FILE` (or use
`HYPERMESH_EVENTS_PRODUCER_TOKEN`). The DB-backed app starts the HTTP worker,
uses its owner tenant inventory, retries failures with bounded backoff, and only
marks rows delivered after acknowledgment. Missing configuration logs a warning
and preserves pending rows. Redirects and non-loopback cleartext destinations
are refused. Payment-bound lease outcomes keep their separate destination and
credentials; the event worker cannot claim them.


### Authoritative event registry

The [events registry](https://github.com/hyperme-sh/controlplane-events/blob/main/src/controlplane_events/schemas/registry.json)
records `payment.succeeded.v3` as existing and v4 as reserved. Plane's canonical
owner is `hypermesh`, with `hypermesh-plane` retained as a compatible producer
alias. `hypermesh.payment.succeeded` uses group
`hypermesh-service-controlplane-events`; `payment.hypermesh.lease.outcome` uses
`configured lease-outcomes subscription`. There is no separate payout-due subscription.
Events wake reconciliation; owner reads and local transactions decide payment
and lease state. There is no shared-log polling or optional cloud event transport.

USD is the default `PAYMENT_LEASE_CURRENCY`. The explicit post-v0 USDC option also
requires `PAYMENT_POST_V0_STABLECOIN_ENABLED=true`. Unpaid Checkout expires after
`PAYMENT_LEASE_CHECKOUT_TIMEOUT_SECONDS` (1800 by default) or the contract deadline.
See [USD lease checkout](docs/agx64-enroll-lease-usd-v0.md) for recovery and scope.

### Safety-flag retention

Non-CSAM flags expire 30 days after flagging and are removed in the review-close
transaction. CSAM flags expire after 365 days; closing review never restarts that
clock. Delayed submissions use the earlier of event time and server creation,
so retries and future event timestamps cannot extend retention. Expired flags
are omitted from operator reads. The existing background sweep removes expired
rows and expired payload-free retry markers on startup and at its configured interval (default one hour); outages or a
disabled sweep can delay physical cleanup and must not be described as successful
erasure. No general-purpose legal-hold extension is implemented here.

Owner migration `0025.sql` updates the database-time retention policies and makes
non-CSAM review closure delete rows even for older writers during a rolling
upgrade. It leaves the base schema identity unchanged. Run the existing owner
migration path before starting this build. Existing retained closed records are
removed by the next sweep. Unit tests cover deadline boundaries, categories,
closure, delayed submissions and future timestamps; the scheduled SQL suite
covers the forced-RLS store. No shared test system was exercised by hand.

Retry markers contain only the random flag ID and expiry, with no person, tenant,
lease or text. They last through the original event retention horizon so a retry
after closure cannot recreate deleted content. Once that marker expires, an
identical delayed event is already too old to store.

### Private-model retention schedule

The operations worker reconciles every retained revision before planning blob
cleanup. A sealed model's inactivity clock starts at sealing (creation if no
seal timestamp exists), then advances with recorded renter execution: activation,
end/failure after activation, and currently active/suspended leases. Viewing,
validation requests and unpaid offers do not reset it. The existing database
fields retain the clock across restarts and later removal of lease history.

The owner-visible revision response includes `inactivity_anchor_at`,
`inactivity_notice_at` and `inactivity_delete_after`. The notice becomes visible
30 days before the 365-day inactivity deadline. This is a durable API notice,
not an email-delivery claim. A missed sweep does not add a new notice grace period.
Renewed execution clears the old notice and computes a new inactivity deadline.

Reconciliation requests deletion at the earlier of that deadline or 90 days after
recorded account closure. It does not append the ordinary configurable deletion
retention period. New placements and validation requests are refused after closure
or expiry, including between sweeps. Existing paid commitments are preserved;
a billing-bound offer is protected through its checkout deadline, while an
unbound provisional offer uses the short claim timeout. An abandoned offer cannot
reserve storage forever. Account closure is never extended
by recent model use.

Preservation holds, existing paid work, outstanding storage grants (including the
one-hour safety margin), and unacknowledged host eviction can delay physical
removal. `/retention-plan` includes per-revision policy deadlines, cleanup-not-before
and the current deletion blocker; it never reports blocked bytes as deleted.
Hold release and terminal lease/eviction updates allow subsequent sweeps to finish.
The existing exact-version inventory and cleanup-complete checks remain mandatory.
Worker outages or disabled operations also delay cleanup; merged code does not
establish installed cleanup. These exceptions need to remain explicit wherever
retention is described. No new automatic email, feature activation, schema change,
package version, or production promotion is introduced by this change.


## Host software controls

Remote host update/revert requests use the existing host-owner scope and a separate tenant-isolated SQL table. Requests carry an immutable binary precondition, target digest, expiry and request ID. Hosts fetch and acknowledge them through dedicated machine-authenticated endpoints; ordinary workload jobs and frozen certification events remain unchanged. Outcomes are idempotent and applied requires the exact healthy target digest. Agent health now records version, build and channel alongside commit.


Host setup uses the shared identity library to verify its tenant session.
Registration records the Host Terms headers when a current installer supplies
the version, SHA-256 and acceptance time. Owners and host support can change
selling through the human jobs endpoint. Service, internal and site credentials
cannot enqueue a selling change.

### Retired lease payment column

The Plane no longer reads or writes `hypermesh_leases.checkout_session_id`.
Existing schemas keep the nullable column during rollout because older Plane
replicas still select it. The owner cleanup in `0043.sql` can drop it after all
replicas and rollback candidates use a build without the mapping. Plane startup
does not run this cleanup.

## AIuditor tenancy authority

AIuditor can call `GET /api/v1/hypermesh/aiuditor/tenant-authority` with the
verified frontend tenant-session bearer and an optional matching `X-Tenant-ID`.
The signed session selects the tenant and subject. The endpoint accepts no
tenant or subject selectors in its URL or body. Exchange tokens and smoke
sessions are refused.

A version 1 response carries `tenant_id`, `subject`, `tenant_active`,
`member_active`, and `approval_allowed`. User supplies the live tenant and
membership facts and evaluates `approval.resolve` for active members.
`approval_allowed` follows User's scoped approval policy. Verify that existing
role-only auditor grants are represented in that policy before switching their
callers to this endpoint. An absent or inactive tenancy returns false for all
three facts. A removed or disabled member cannot resolve approvals. A failed
or invalid owner lookup returns 503. AIuditor still checks the human account
and interactive authentication evidence before applying a decision. Clients
must check the returned tenant and subject and fetch current facts for each decision.

Plane uses its existing `HOST_IDENTITY_OWNER_URL`,
`HOST_IDENTITY_OWNER_TOKEN_FILE`, and `USER_AUTHORITY_URL` configuration for
these reads. The marketplace identifier is the `tenant_id` in Plane's existing
`GET /api/v1/hypermesh/public/host-installation` response. Marketplace
provisioning remains with the identity owner.

## Auth issuance

Auth sends a bearer credential dedicated to this operation
(`PLANE_AUTH_ISSUANCE_TOKEN`) to
`POST /api/v1/hypermesh/internal/auth/issuances` over private HTTPS.
Send `token_sha256` (lowercase hex), `tenant_id` (nonzero UUID or null) and
`events`. For a tenant, include one or both distinct Auth login success and
token issued v1 events as `event_type` and `payload`. For unscoped tokens send
an empty list. Never transmit the issued token. Plane derives the existing
UUIDs and returns `issuance_id` and ordered `event_ids` after commit. Retry
the identical request on uncertain delivery. A conflict returns 409 and
rolls back the batch. Invalid requests return 422, unauthorized requests
403 and missing configuration or storage 503.

Configure a distinct Auth producer credential in `AUTH_EVENTS_PRODUCER_TOKEN`
for Plane to forward these rows to `HYPERMESH_EVENTS_INGEST_URL`. Without it
the events remain queued. Keep the Plane producer credential separate.

## Private data credentials

Plane owns the only Hypermesh database, including its schemas and migrations.
Clients call the internal data routes over HTTPS with one Authorization bearer
header. Give each operation a different random value, shared only between
Plane and the caller that needs it. Each name below is prefixed with
`PLANE_` and ends with `_TOKEN`.

| Caller | Operation names |
| --- | --- |
| Auth | AUTH_ISSUANCE |
| User | USER_STATUS, USER_RESET, USER_BANS |
| ACL | ACL_CHECKPOINT, ACL_KEYRING, ACL_CREDENTIAL, ACL_JOURNAL |
| Storage recovery | STORAGE_MEDIA |
| Storage runtime | STORAGE_READ, STORAGE_ADMIN, STORAGE_WIRE |
| Storage deployment | STORAGE_DEPLOY |
| Payment | PAYMENT_READ, PAYMENT_SETTINGS, PAYMENT_PAYER, PAYMENT_WEBHOOK, PAYMENT_BUDGET |

Only the Payment outcome reader also accepts a file, via
`PLANE_PAYMENT_READ_TOKEN_FILE`. Configure exactly one source for that role.
Missing or reused credentials disable the affected operations. Keep deployment
credentials out of runtime clients. A service token authenticates the caller.
The operation must still enforce its tenant and resource scope.

### AIuditor native lease contracts

Set `AIUDITOR_CONTRACT_BACKEND=internal` for AIuditor native checkout with
`AIUDITOR_SERVICE_URL` and `AIUDITOR_INTERNAL_TOKEN`. Plane accepts signed
contracts only with internal accounting and no provider rail in this mode.
Leave the backend unset for existing rail-specific clients. A paid token or
an explicit rail cannot be combined with internal mode.

See [native lease contracts](../../docs/features/aiuditor-contracts.md) for the response binding and failure behavior.
