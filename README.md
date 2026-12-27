# Hypermesh plane

The Plane owns host admission, leases, tenant-scoped accounting and host identity
bindings. Runtime package `hypermesh-service` remains 0.2.0. The host-binding
contract and neutral accounting package remain in the application workspace.

## Validation and containers

Use Python 3.13 and uv 0.11.26. `bash scripts/check-package.sh --fixtures` runs
source, installed-wheel and rebuilt-source unit/contracts. The application lock
selects reviewed dependencies; intermediate wheels are internal build inputs.
CI uses the reviewed dependency fixtures in `tests_artifacts/dependencies/`
without a repository-scoped read token.

Both runtime variants use the configured Payment owner HTTP API for billing.
Public dependencies are fetched without credentials. CI scans source and every
final-image layer, verifies installed service bytes, and inventories licenses.
Qualified main builds advance the moving TEST container channel. Published images
use version or channel tags (`test`, semver releases, main qualification tags).
Digests may record provenance but are never required for deploy; peers need not
update together.

Integration/e2e, durable stack checks and full owner/SDK/database suites belong
to Infra's scheduled `plane-owner` lane. Do not execute or dispatch them manually.
PR results do not establish shared TEST readiness.

## Publication boundary

The Plane, host-binding and neutral accounting Apache-2.0 licenses are preserved.
Owner LICENSE/NOTICE bytes are checked in internal builds and runtime containers.
Third-party notice texts now travel inside both container variants; see
[dependency notices](docs/third-party-notices.md).
Source and replacement obligations apply to public redistribution.

See [the neutral boundary](docs/public-core-boundary.md),
[release policy](docs/release-policy.md), and the
[service contract](products/hypermesh/README.md).

## Runtime distribution

Runtime builds do not download or bundle third-party source archives. Owner
LICENSE/NOTICE and dependency legal texts remain in the image. Source-bundle
records describe earlier builds only; no separate source container is introduced.

## Container image selection

Container builds and CI select images by version or channel tag. CI checks
Dockerfiles, Compose files, and workflow image declarations for digest selectors.
A resolved digest may be recorded as provenance.

## Database ownership

Plane owns the sole Hypermesh database, all schema changes and migrations.
Auth, User, ACL, Storage and Payment must use authenticated Plane HTTP operations.
Each operation owns its transaction, including any event writes. Clients receive
neither database credentials nor table grants. This transition is tracked in
[Plane #28](https://github.com/hyperme-sh/plane/issues/28).

Migration 0052 adds tenant-scoped Auth issuance digests alongside Plane's
service_outbox and event_inbox. It requires no peer change and does not import
legacy rows or switch Auth traffic. Preserve existing issuance IDs and unique
tenant/digest pairs during import before switching writers.

### Domain schema transition

Plane installs the following additive migrations under its existing startup
lock. These are empty baselines. None switches writers or copies legacy rows.

| Migration | Data | Source revision |
| --- | --- | --- |
| 0053 | Identity, membership and scope | user-service 578b48d |
| 0054 | Casbin, sharing, recovery, witnesses and keyring | acl-service 4cca221 |
| 0055 | Billing, Connect, allocations and settlements | payment-service c57ddb3 |
| 0056 | Tenant provider selection | controlplane-core c59b51f |

The existing Plane event tables serve all four domains. Storage and ACL refer
to the same tenant IDs as identity. Share rows enforce tenant isolation, with
no cross-tenant lookup function granted to callers. Payment keeps the existing
private-test delete restriction and fails closed without test authority.
Import tenants before dependent rows. Reconcile identities, pending events and
tenant counts before moving any writer. Additional stores and data APIs are
tracked in #28.

The payment import must map the legacy Stripe customer, subscription, session
and account identifiers to `customer_reference`, `subscription_reference`,
`checkout_reference` and `provider_account_reference`. The settings table is
`payment_provider_settings`, with `webhook_secret` and `provider_secret_key`.
Keep the provider-specific wire format in Payment.

The TEST publisher keeps existing version tags. It fills a missing ACR version
and updates both `latest` aliases from the checked build archived by this run.
Core writes its `latest` and major.minor aliases from the same local image
snapshot used for a missing version. A retry keeps the existing version and
refreshes aliases only while the commit is still the main tip.
