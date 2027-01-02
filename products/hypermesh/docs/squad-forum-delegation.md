# Squad forum delegation, account link and bot bindings


Plane accepts squad work on Hypermesh compute only when three durable objects line up: a **Plane account link** (SEA owner key bound to a Hypermesh account), an **owner-signed agent delegation** read through ACL, and an **owner-signed bot-to-agent binding** stored in Plane. The account link and the delegation are separate objects. s3r.ch sends `forum_id` and `delegation_id` on `/forum/tasks` and `/forum/control`; Plane reads current authority through the ACL delegations journal itself and never treats a forwarded delegation payload as authority.

Per-forum `hm_fop_` and `hm_fcm_` credentials, `HYPERMESH_FORUM_CONTROL_AUTHORITY`, `HYPERMESH_FORUM_COMMIT_AUTHORITY`, `/forum/control-current`, and `/forum/authorize-update` are removed before v1.

Owner-schema migration `0049.sql` updates the Squad tables introduced in `0038.sql` for P-384. Revoke a previous account link before submitting a fresh link for the same owner.

## Product decisions (implemented)

1. **Resource ownership** — On every forum gate, Plane compares the bot row's `tenant_id` and `owner_id` to the active account link, and any implicated active lease row's `tenant_id` and payer to the linked Hypermesh `owner_id`. In v0 the payer is `hypermesh_leases.renter_user_id` (the renter's account at checkout); there is no separate payer column and none is added. No deployment pins and no new columns.
2. **Wrong bot** — ACL delegations are bot-free. Authorization for a specific bot and agent uses the owner-signed **bot binding** (forum, bot, agent SEA key) plus the delegation enrollment nonce for `forum_id`; wrong-bot refusals are binding mismatches, not delegation ACL fields.
3. **Bot-binding bytes** — The signed LP includes `owner_sea_pubkey`. Submit refuses when the pubkey does not match the active account link for that key.
4. **Forum id in production** — Wrong-forum is enforced only through the ACL delegation enrollment nonce and the request `forum_id`. There is no `HYPERMESH_SQUAD_TEST_FORUM_SCOPE` or other test-only env gate (per design Secrets).
5. **ACL authority** — Plane calls the ACL delegations snapshot, verifies P-384 on the delegation record, and checks revocation rows in that snapshot. It does not reimplement SociACL `verifyAgentDelegation` trust-history rules beyond the snapshot response.

## Account link

The account link needs both sign-ins. The UI flow lives in s3r.ch **Agent access**. While signed in to Hypermesh (tenant-session JWT on the Plane API), the owner requests a link challenge, signs it with their Squad SEA P-384 key, and submits the signature. Plane stores the mapping from that SEA public key to the Hypermesh `user_id` and `sub` from the session that issued the challenge. Unlinking or revoking the link in Plane stops every bot forum route for squads owned by that SEA key.

### Challenge

`POST /api/v1/hypermesh/squad/account-link/challenge`

| Header | Value |
| --- | --- |
| `Authorization` | Hypermesh tenant-session JWT for the linking owner |
| `X-Tenant-ID` | Tenant UUID |

Response `200`, `Cache-Control: no-store`:

```json
{
  "version": 1,
  "challenge": "<JWT>",
  "expires_at": 1730000000
}
```

The challenge is a compact JWT. Payload fields:

| Claim | Value |
| --- | --- |
| `iss` | `SQUAD_ACCOUNT_LINK_ISSUER` (deployment HTTPS origin, no path) |
| `aud` | `squad-plane-account-link-v1` |
| `jti` | UUID v4 |
| `nonce` | 32-byte lowercase hex |
| `exp` | Unix seconds, at most 300s after issue |
| `tenant_id` | Matching `X-Tenant-ID` |
| `owner_sub` | JWT `sub` from the Hypermesh session |
| `owner_id` | Resolved Hypermesh user UUID for that session |
| `purpose` | `squad-account-link` |

The JWT is signed with the Plane Ed25519 account-link issuer key (distinct from lease tickets and from s3r.ch session keys). The challenge is bound to the owner's Hypermesh session at issue time: a different session or subject cannot submit it.

### SEA signature

The owner signs the challenge with the SEA P-384 key they are linking. Exact signed bytes are the length-prefixed concatenation of UTF-8 fields (little-endian `uint32` length before each field), in order:

1. `squad-plane-account-link-v1`
2. JWT `iss`
3. JWT `aud`
4. JWT `jti`
5. JWT `nonce`
6. decimal string of JWT `exp`
7. JWT `tenant_id`
8. JWT `owner_sub`
9. JWT `owner_id`
10. SEA public key being linked (`<x>.<y>` base64url, 64+64)

The signature is ECDSA P-384 over SHA-384 of those bytes, compact `r||s`, base64url (the SociACL `verifyKeySignature` encoding).

### Submit

`POST /api/v1/hypermesh/squad/account-link/submit`

Same `Authorization` and `X-Tenant-ID` as challenge (same Hypermesh session family; `owner_sub` and `owner_id` must match the challenge).

```json
{
  "version": 1,
  "challenge": "<JWT from challenge response>",
  "sea_pubkey": "<x>.<y>",
  "signature": "<base64url compact P-384 signature>"
}
```

Plane verifies the JWT, consumes `jti` once, verifies the SEA signature over the bytes above, and inserts a row in `squad_account_links`. A second active link for the same `sea_pubkey` or the same Hypermesh `owner_id` returns `409`.

### Portal list and unlink

`GET /api/v1/hypermesh/squad/account-links` — same Hypermesh owner session. Returns `{ "version": 1, "links": [ { "link_id", "sea_pubkey", "linked_at", "revoked_at" } ] }` for the authenticated user (no revoked rows unless `?include_revoked=1`).

`DELETE /api/v1/hypermesh/squad/account-links/{link_id}` — owner session; sets `revoked_at`. Idempotent if already revoked.

Account-link state lives in Plane PostgreSQL only (not s3r.ch, not ACL).

## Agent delegation (ACL)

The [owner task status operation](../../../docs/features/squad-task-status.md)
uses the same forum:read delegation. Plane takes the agent principal from the
stored task. Clients cannot send an action or select a principal on this route.

On `/forum/tasks` and `/forum/control`, the JSON body includes:

| Field | Routes |
| --- | --- |
| `forum_id` | `/forum/tasks`, `/forum/control`, `/forum/container-binding` |
| `delegation_id` | `/forum/tasks`, `/forum/control` |

Minted Squads use `POST {ACL}/internal/plane/{scope}/snapshot` with a `svc-plane` bearer scoped to `acl.squad.lookup` for ACL and the tenant header. Only for named legacy forums, Plane loads the delegation by `delegation_id` from `POST {ACL}/api/v1/acl/sociacl/delegations/{scope}/snapshot` at the request evaluation time, using the Plane service credential (`X-Api-Key`, `X-Tenant-ID`). It verifies the SociACL agent delegation record, revocation rows, and P-384 signature locally. s3r.ch does not forward delegation bytes; only the id.

For minted forums, [journal selection](../../../docs/features/squad-task-status.md#journal-selection)
uses the owner encoded in the forum and the unique forum suffix. A failed
read never triggers a second lookup against a different journal.

Required delegation properties for forum admission:

- `principal` is the forum owner's SEA public key.
- `agent` equals the request `principal` field (assignee SEA key).
- `audience` is the configured s3r.ch HTTPS origin.
- `scopes` includes `forum:read` for task intake; pause/resume on `/forum/control` is owner-only (see below).
- `nonce` begins with `sha256(JSON.stringify(["s3rch-squad-enrollment-v1", forum_id])).hex.slice(0, 32)`.
- Not expired or revoked at evaluation time.

## Bot-to-agent binding

The owner signs a binding in s3r.ch; Plane stores and checks it.

`PUT /api/v1/hypermesh/squad/bot-bindings`

Hypermesh owner session plus owner-signed record:

```json
{
  "version": 1,
  "forum_id": "<squad forum id>",
  "bot_id": "<uuid>",
  "owner_sea_pubkey": "<owner x>.<owner y>",
  "agent_pubkey": "<agent x>.<agent y>",
  "issued_at": 1730000000,
  "sig": "<base64url>"
}
```

Signing bytes (length-prefixed, same encoding as account link):

1. `squad-plane-bot-binding-v1`
2. `tenant_id`
3. `forum_id`
4. `bot_id`
5. `owner_sea_pubkey`
6. `agent_pubkey`
7. decimal `issued_at`

The signer must be the forum owner's SEA key. An active account link must exist for that key and the session owner. The authenticated account must own the bot in the request tenant. The binding is immutable; a new agent requires a new binding row after revoking the old one.

## Bot forum routes

All routes under `/api/v1/hypermesh/bots/{bot_id}/forum/*` share the same admission gate before bot state changes:

1. **Account link** — forum owner SEA key (from delegation `principal` or binding) has an active `squad_account_links` row whose `owner_id` matches the bot's Hypermesh owner and whose tenant matches `X-Tenant-ID`.
2. **Resource ownership** — the bot, active assignment, any model lease implicated by the request, the tenant, and the payer organization belong to that linked Hypermesh account (same `owner_id` / billing context as the link).
3. **Delegation** — for `/forum/tasks`, current ACL delegation identified by `delegation_id` (see above).
4. **Bot binding** — stored binding matches `forum_id`, `bot_id`, and request `principal`.

### Request bodies (version 1)

Shared scope fields on `/forum/tasks` and `/forum/control`:

`forum_id`, `delegation_id`, `source_task_id`, `assignment_id`, `session_id`.

`/forum/tasks` adds assignee `principal` and task kind fields (unchanged from [squad-forum-bot-intents.md](squad-forum-bot-intents.md)).

`/forum/control` optional `action`: `pause` or `resume` (owner-only — see below).

Task intake and run control use the Hypermesh tenant-session JWT s3r.ch
forwards from the Squad owner. Artifact publication uses the delegated
contributor signature below.

### Managed artifact publication decision

`POST /api/v1/hypermesh/bots/{bot_id}/forum/publications` accepts
`X-Tenant-ID` and a version 1 JSON body containing `forum_id`, `task_id`
(the Plane task UUID), `assignment_id`, `session_id`, `delivery_id`,
`delegation_id`, `principal` (the contributor's SEA public key),
`artifact_kind` (`brief`, `workbook`, or `preview`), `digest` (the
lowercase SHA-256 hex digest of the exact artifact submission), and
`signature`. The contributor signs the following UTF-8 strings, in order,
each prefixed by its four-byte little-endian byte length:

```text
squad-plane-artifact-publication-v1
tenant_id
bot_id
forum_id
task_id
assignment_id
session_id
delivery_id
delegation_id
principal
artifact_kind
digest
```

Use lowercase canonical UUIDs and SEA P-384/SHA-384 with an unpadded
base64url signature over the compact 96-byte `r || s` encoding. ACL can
forward the signed request using its existing transport. Plane authenticates
the submission through the signature, the original current owner-signed ACL
delegation, and the bot binding.

Plane accepts only a completed delivery under the current assignment,
connection, local consent, and editor deadline. Under the bot row lock it
retains one digest per artifact kind, ordered with cancellation and
reassignment, and returns `{"version":1,"digest":"…"}` after commit. An
identical retry under current authority returns the same decision. A wrong
signature or refused grant returns 403. A stale delivery, missing original
delegation, cancellation, or different digest for the same kind returns 409.
If the authority service is unavailable the request fails closed. Tasks
admitted before the original delegation was recorded require a new managed
delivery to use this operation.

The response is Plane's decision for this submission. ACL obtains the
decision before taking its protected write lock, matches it to the exact
submission, and checks the current ACL delegation through its own commit.
s3r.ch owns artifact revision storage.

### Pause and resume

`action: "pause"` and `action: "resume"` on `/forum/control` are **owner-only** run controls over the bot's current assignment. Plane requires:

- The Hypermesh session owner matches the account link for the forum owner SEA key.
- No agent delegation alone is sufficient for pause/resume (delegation `agent` must not be the controlling party for these actions).

Status-only control (no `action`) still follows the task/delegation path.

### Removed routes

- `POST .../forum/control-current` — delete; browser pause uses `/forum/control` through s3r.ch with owner session.
- `POST .../forum/authorize-update` — retired with the per-forum credentials. ACL uses the signed delivery decision for managed artifacts.

`POST .../forum/container-binding` stays; it uses the same account-link, delegation, and ownership gate instead of `HYPERMESH_FORUM_CONTROL_AUTHORITY`.

## Error codes

Forum and account-link refusals return `403` or `409` with a JSON body `{ "code": "<machine code>", "detail": "<human text>" }`:

| Code | Meaning |
| --- | --- |
| `squad_account_link_missing` | Forum owner has no active account link |
| `squad_account_link_wrong_account` | Active link maps the SEA key to a different Hypermesh user |
| `squad_account_link_revoked` | Link was revoked |
| `squad_resource_owner_mismatch` | Bot, lease, tenant, or payer does not belong to the linked account |
| `squad_bot_binding_missing` | No binding for this bot, forum, and agent |
| `squad_bot_binding_mismatch` | Binding does not match the request |
| `squad_delegation_missing` | ACL has no delegation for `delegation_id` |
| `squad_delegation_revoked` | Delegation revoked |
| `squad_delegation_expired` | Delegation past `expiresAt` |
| `squad_delegation_wrong_forum` | Delegation nonce does not match `forum_id` |
| `squad_delegation_wrong_agent` | Delegation `agent` does not match request `principal` |
| `squad_delegation_wrong_bot` | Control route with no matching forum assignment principal (status path) |
| `squad_owner_control_required` | Pause/resume without owner authority |

## Configuration

| Variable | Purpose |
| --- | --- |
| `SQUAD_ACL_ORIGIN` | HTTPS ACL service origin |
| `SQUAD_ACL_TENANT` | Tenant for ACL reads |
| `SQUAD_ACL_SCOPE` | Optional named legacy forum scope only. Minted Squad forums always derive their own journal. |
| `SQUAD_ACL_API_KEY` | API key for named legacy forums only |
| `PLANE_PRIVATE_KEY` or `PLANE_PRIVATE_KEY_FILE` | Signing key for minted Squad lookups with `KEYCLOAK_CLIENT_KEY_ID`, `KEYCLOAK_ISSUER` and `KEYCLOAK_JWKS_URL` |
| `SQUAD_S3RCH_ORIGIN` | Expected delegation `audience` (s3r.ch origin) |
| `SQUAD_ACCOUNT_LINK_ISSUER` | `iss` for link-challenge JWTs |
| `SQUAD_ACCOUNT_LINK_SEED` | Plane-only Ed25519 seed for challenge JWTs (64 lowercase hex characters) |

## Shared model lease

The shared sponsor model lease section in [squad-forum-bot-intents.md](squad-forum-bot-intents.md) still applies for remote-agent work. Forum admission no longer uses deployment-configured `hm_fop_` JSON; it uses account link, ACL delegation, and bot binding above. Model-lease isolation tests remain in Hypermesh's own suite.

`POST /leases` does not branch on deployment tier, tenant, or catalog fixtures for Squad forum work. Forum and Squad flows that need a loaded-model lease use the same renter billing principal and self-use verification path as every other lease offer. There is no TEST-only model lease admission module or env switch.

## Disposable TEST owner

The focused delegation job prepares the declared fresh forum actor in Compose
with `python -m hypermesh_service.squad_owner_fixture`. It passes the new issuer
subject, email and retirement flag on stdin. The command creates only a basic
s3r.ch TEST member and verifies the same active, unbanned membership used by
the browser. A duplicate or refused enrollment rolls back. Retirement disables
only the matching fixture. Browser requests never create membership.
