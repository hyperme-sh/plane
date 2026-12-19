# Contributor guidance

Organization-wide standing rules (including R56 for feature issues and docs) are maintained in [FyberLabs/infra AGENTS.md](https://github.com/FyberLabs/infra/blob/main/AGENTS.md). Public design and roadmap live in [hyperme-sh/docs](https://github.com/hyperme-sh/docs).

The service lives in `products/hypermesh`. Preserve host identity, tenant scope, lease state transitions, and durable usage accounting.

See [README.md](README.md) for development instructions. Run unit and contract checks in CI.

Never add checked-in per-file hash contracts or packaged-file SHA-256 manifests for releases. A version tag identifies a release. Use digests only to verify complete artifacts.

Follow the [lease contract and payment-provider specification](https://github.com/hyperme-sh/controlplane-sdk/blob/main/docs/contract-payment-provider.md) when changing lease, currency, provider or failure handling.