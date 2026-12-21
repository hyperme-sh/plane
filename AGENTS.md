# Contributor guidance

Standing operating rules — global rule home **R1**, cross-repo **Contract-then-spec** PR ordering **R57**, CI and release policy, database ownership (**R44–R46**), and the feature-doc workflow **R56** — live once in [FyberLabs/infra `AGENTS.md`](https://github.com/FyberLabs/infra/blob/main/AGENTS.md). Public design, architecture, and the [roadmap](https://github.com/hyperme-sh/docs/blob/main/planning/roadmap.md) live in [hyperme-sh/docs](https://github.com/hyperme-sh/docs). This file keeps **hyperme-sh/plane** instructions only; do not restate infra rules here.

## Control ↔ Plane ↔ Services

**hyperme-sh/plane** is the canonical conscious data and transaction handoff layer between:

- **Control** — reading, configuration, policy, billing/ledger, and Spanopticon verification that operate on Plane-backed state through authenticated APIs, not direct SQL.
- **Services** — visor, host, runners, domain services, and portal consumers that read and write durable state only through Plane HTTP operations and typed events.

Plane owns the sole Hypermesh PostgreSQL schema, all migrations, transactional outbox/inbox behavior, and the typed API/event contracts that define cross-repo handoffs.

### Contract-then-spec merge order

Follow infra **R57**. For work that spans Control, Plane, Services, and Spanopticon:

1. Land **database schema, migrations, and typed handoff API/event contracts** in **hyperme-sh/plane** first.
2. Open **Spanopticon integration or end-to-end spec** pull requests only after the Plane contract is available (merged, or explicitly stacked on the open Plane contract PR).
3. Open **service consumer** pull requests (host, gateway, portal, and other domain services) after the Plane handoff surface exists.

Do not add consumer SQL, peer migrations, or speculative HTTP/event shapes in other repositories ahead of the Plane contract.

### Feature documentation

When Plane owns a feature’s contract or runtime behavior, keep durable docs in `docs/features/<slug>.md` and update them in the same Plane pull request as the schema or API change. Link bidirectionally with the matching material in **hyperme-sh/docs** (**R56**).

## Plane service development

The runtime service lives in `products/hypermesh`. Preserve host identity, tenant scope, lease state transitions, and durable usage accounting.

See [README.md](README.md) for validation, containers, publication boundaries, and database ownership. Use Python 3.13 and uv as documented there. `bash scripts/check-package.sh` runs source, installed-wheel, and rebuilt-source unit and contract checks; use `--fixtures` when the reviewed dependency fixtures are required.

Run unit and contract checks in CI. Integration, end-to-end, durable stack, and full owner or SDK database suites live in **hyperme-sh/spanopticon** (VPN-scheduled batches per [FyberLabs/infra#5190](https://github.com/FyberLabs/infra/issues/5190) and ephemeral Spanopticon PR CI); do not execute or dispatch them manually on shared resources ([infra **R6**](https://github.com/FyberLabs/infra/blob/main/AGENTS.md)).

Never add checked-in per-file hash contracts or packaged-file SHA-256 manifests for releases. A version tag identifies a release; use digests only to verify complete artifacts.

Follow the [lease contract and payment-provider specification](https://github.com/hyperme-sh/controlplane-sdk/blob/main/docs/contract-payment-provider.md) when changing lease, currency, provider, or failure handling.