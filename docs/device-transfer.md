# Plane composition for existing SEA identities

Runtime identity, relay,
authority and UI stay in their owners. The plane owns the supported client
inventory and generated-configuration contract; it imports no owner verifier.

Run the generator from the Spanopticon checkout with the Plane inventory.

```sh
python3 deployment/device_transfer.py \
  --config /private/pairing.json --output /private/generated-pairing
```

Spanopticon owns the generator and its output checks. Output is an
additive overlay for the existing service names; merge it with the base Compose
configuration. It does not start services, write owner databases, create identities
or run migrations. Preserve moving TEST image channels and independent compatible
peer updates. No startup identity, tenant or grant creation is introduced.

`deployment/device-transfer.example.json` is a schema example, not a provisioned
fixture. Supply declared deployment origins, audience, tenants and existing private
owner file paths. Only hyperme.sh portal and s3r.ch are supported. Each shipped
client accepts same-application, same-origin transfer; crossApplicationPairs must
be explicitly empty. A nonempty cross-application pair is refused, not silently
accepted. Unknown apps, missing config, duplicate app/tenant scopes and wrong
origins refuse. Limit the total to eight scopes to match the current Auth contract.

The overlay configures Auth and edge from the same exact scope list. Auth keeps
its existing DATABASE_URL through its private environment file. Apply Auth's
`0005_sea_pairing.sql` using the owning migration command before enabling scope
configuration. Retain cleanup until old scopes' bounded retained rows expire.
ACL receives only a read-only private directory and bindings-file path; install
its existing protected PostgreSQL source and policy there. Paths inside bindings
must use `/run/device-transfer-private`. Policy scopes, complete history/trust,
active principal status and expiry remain ACL/account-owner responsibilities.
Do not generate eligibility or person bindings from browser selections.

The edge companion exposes only POST relay session actions plus ACL state/current.
Sender and ACL requests carry a normal person bearer and matching tenant header;
the owners enforce `auth:device:transfer` and `acl:identity:transfer`. Receiver
bootstrap uses only its narrow capability; no unrelated auth path is opened.
Origin/scope checks, byte/rate/concurrency limits, deadlines, sanitized access logs
and no-store responses apply. Ingress must preserve required Origin/tenant/pairing
headers, normalize the client-facing Host/proto, and never log bodies or capability
headers. OIDC `/auth/me` remains normally authenticated for the portal binding.

The portal receives PORTAL_DEVICE_TRANSFER_CONFIG server-side and exposes only
its verified account scope through the existing config BFF. s3r.ch receives
S3RCH_DEVICE_TRANSFER_CONFIG and its existing private OIDC environment, including
the registered `/api/identity/device/callback`. The safe capabilities document
says configured, never ready. It contains no private file paths or credentials.
No provider credentials, roles, grants or sessions are transferred with a key.

The reusable recipe is Spanopticon `docs/device-transfer.md`. Scheduled CI covers the portal and s3r.ch flows. Required fixtures include
existing people/tenants, normal OIDC scopes, protected complete key history and
active eligibility, separate browsers, PRF and camera drivers. Missing fixtures
block; no substitute users, injected tokens or shared TEST resets. Configuration
and PR unit/contracts do not establish deployment or nightly readiness.
