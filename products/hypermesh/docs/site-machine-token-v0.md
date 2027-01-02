# Spanopticon machine / site token (v0)

**Status:** mint + verify decided — Hypermesh / Hyperme.sh plane  
**Companion:** [fyber.auditor API v0](https://github.com/Brewnix/inference-iface/blob/main/docs/fyber-auditor-api-v0.md) (auth section)  
**Companion door:** [fyber-auditor-v0](fyber-auditor-v0.md) · [brewnix-executor-bridge-v0](brewnix-executor-bridge-v0.md)  
**Out of scope:** site mTLS, public-internet network design, GHCR pull  
**Live `sell_state` read:** [heartbeat-sell-state-v0](heartbeat-sell-state-v0.md)

Hypermesh (also Hyperme.sh). Never bare Hyperme.

Brewnix sites present this token on later plane doors:

```http
Authorization: Bearer <spanopticon-machine-site-token>
```

`site_id` on the token is the **sole scope**. When a later body carries `site_id`, it must equal the token site. Unknown / invalid / expired / revoked → reject. Cross-site ticket ids are a later auditor 404.

## What this is (and is not)

This is a **new** hashed opaque credential. Do **not** reuse:

| Credential | Prefix / shape | Role |
|------------|----------------|------|
| Host `device_secret` | `hm_dev_…` | Box enroll / heartbeat / jobs |
| Router service secret | `hm_gw_…` | Fyber router pull |
| Signed lease ticket | `hm1.…` | Paid chat grant |
| Renter portal API key | `prefix.secret` | Portal / renter (`purpose: renter` \| `ir` \| `service`) |

`purpose: service` portal API keys stay for Spanopticon’s own workers. They are **not** the Brewnix site path.

## Shape

| Piece | Value |
|-------|--------|
| Prefix | `hm_site_` |
| Storage | SHA-256 of the full token (`secret_hash`). Plaintext shown once at mint. |
| Scope | One `site_id` (lowercase identifier, e.g. `net-tn-cottage`) |
| Lifetime | Revokeable. Optional `expires_in_seconds` (60s–365d) at mint. |
| Lookup | Hash match in the Hypermesh store. No JWT. |

Lease tickets are Ed25519 because the Fyber gateway verifies locally without a control-plane hop. Site tokens are verified **on Spanopticon** (later fyber.auditor / Brewnix jobs). Operators need revoke. Hash-at-rest matches host / router secrets.

## Operator mint (portal human)

Gated like other Hypermesh host writes: portal JWT at the control-plane edge plus `X-Tenant-ID`, and the caller's organization must own the site (see [Site owner organization](#site-owner-organization)).

```http
POST /api/v1/hypermesh/site-tokens
X-Tenant-ID: <marketplace-tenant>
Content-Type: application/json

{"site_id": "net-tn-cottage", "name": "cottage edge", "expires_in_seconds": null}
```

```json
{
  "id": "<uuid>",
  "tenant_id": "<uuid>",
  "site_id": "net-tn-cottage",
  "credential_prefix": "8-char prefix",
  "name": "cottage edge",
  "created_at": "…",
  "expires_at": null,
  "revoked_at": null,
  "token": "hm_site_…"
}
```

`token` is shown once. List never returns it. `DELETE /api/v1/hypermesh/site-tokens/{id}` sets `revoked_at`.

## Site owner organization

Every `site_id` in a tenant has one owner organization (`hypermesh_sites.owner_org`).

| Action | Who may do it |
|--------|---------------|
| Mint or revoke a site token | The site's owner organization, or host support (`operator:support` sessions, `purpose: service` API-key tokens, the internal token). Another organization gets **403**. |
| Bind a device (`PATCH /devices/{id}` with `site_id`, or `POST /devices` with `site_id`) | The device's owner organization or host support, and the device's organization must own the site: **403** otherwise, **409** when the site has no owner. Unbinding (`site_id: ""`) needs only device ownership. |
| `/site/jobs`, `/site/devices` with a site token | Only devices of the site's owner organization. Other devices are **404**, the same as a device bound to another site. |

A site is created on first use. A token mint creates it owned by the caller's organization; a device bind or a device created with a `site_id` creates it owned by the device's organization. Host support minting for a new site creates it without an owner.

Binds, device creation with a `site_id`, and token mints write only while the site's owner is still the one the request checked: each bind or token insert runs in one transaction that holds a share lock on the site row, so it cannot interleave with an owner change. A device created with a `site_id` is stored unbound and then bound this way. If host support changed the owner after the request's check, the request stores nothing (a new device is removed) and returns **409**; retry it.

### Sites without an owner

`owner_org` is null when the `hypermesh_0056_site_owner_org` backfill found no active bound devices, or devices from more than one organization. The migration logs each such site by tenant and `site_id`. For these sites:

- Only host support can mint or revoke tokens, and no device can bind.
- Existing tokens act on a device only while every active device bound to the site belongs to that device's organization. With devices from several organizations the request is denied (**404**) and a warning naming the site and token is logged.

### Assigning an owner (host support)

Read the site, including the organizations of its active bound devices:

```http
GET /api/v1/hypermesh/sites/{site_id}
X-Tenant-ID: <tenant>
Authorization: Bearer <operator:support session>
```

```json
{"site_id": "net-tn-cottage", "owner_org": null, "created_at": "…",
 "bound_device_orgs": ["<org uuid>", "<org uuid>"]}
```

Set the owner:

```http
PUT /api/v1/hypermesh/sites/{site_id}/owner
X-Tenant-ID: <tenant>
Authorization: Bearer <operator:support session>
Content-Type: application/json

{"owner_org": "<org uuid>"}
```

Only host support may call it; organization sessions get **403**. `owner_org` must be a host organization of the tenant, meaning one that owns a device in the tenant or is bound to an identity there (`host_organization_bindings`); otherwise the call returns **422**. It creates the site row when needed and logs the previous and new owner.

Every call revokes all live tokens for the site, because they may have been minted under an earlier owner or by host support. This includes calls that set the owner the site already has, since two overlapping assignments could otherwise leave a token from the intermediate owner alive. Token verification re-reads the token row from the database on every request, so the revocation applies on every replica and on every site-token route (devices, jobs, auditor tickets, grants). A secret missing from this replica's memory is loaded by its hash before the request is rejected, so a token minted on another replica is accepted while that row is live, and a revoked or expired row, including one an owner change revoked, is still rejected. The lookup is one indexed query: the `site_token_lookup_by_hash` row-level security policy shows only the row whose hash the verifying transaction set in `app.site_token_hash`, so no tenant has to be selected first. A site-token request that authenticated just before an owner change committed re-reads its token after reading the owner (devices, jobs) and after reading or writing auditor tickets and grants. Because the change revokes the tokens in the same transaction, such a request gets **401**, and a ticket, grant or ack it wrote is removed. A new `/site/jobs` job is inserted in one transaction that holds a share lock on the token row and checks that the token is still live, so a Host never sees a job from a revoked token: the insert either commits before the revocation or stores nothing and returns **401**. The owner then mints fresh tokens. Devices of other organizations still bound to the site stop being reachable through its tokens; rebind or unbind them with `PATCH /devices/{id}`.

## Verify (reusable helper)

`hypermesh_service.site_auth.require_site_machine_token` / `verify_site_machine_token` return `{ site_id, token_id, tenant_id, credential_prefix }`.

HTTP check (same helper):

```http
GET /api/v1/hypermesh/site-tokens/me
Authorization: Bearer hm_site_…
```

Missing / garbage / `hm_gw_` / `hm_dev_` / `hm1.` / renter API key / expired / revoked → **401**. Optional `X-Tenant-ID` must match the token tenant or **403**. Later doors call the helper; they do not reimplement hash compare.

`require_token_site_id(principal, body_site_id)` rejects a body `site_id` that does not match the token.

## Logging

No plaintext token, prompt body, or packet payload in logs, the event bus, or list responses. `credential_prefix` is the support handle.

Alembic `0015_site_machine_tokens` persists `hypermesh_site_tokens` with tenant RLS. Owner chain revision `hypermesh_0056_site_owner_org` adds `hypermesh_sites` with tenant RLS and backfills owners. It also revokes every site token that is still live, because a token minted before sites had owners cannot be attributed to an organization; it logs each affected site, and the owner mints new tokens after the upgrade.
