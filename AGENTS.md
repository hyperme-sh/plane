# Contributor guidance

The service lives in `products/hypermesh`. Preserve host identity, tenant scope, lease state transitions, and durable usage accounting.

See [README.md](README.md) for development instructions. Run unit and contract checks in CI.

A version tag identifies a release. Verify downloadable artifacts by their complete digest. Keep per-file checksum manifests out of release contracts.

Follow the [lease contract and payment-provider specification](https://github.com/hyperme-sh/controlplane-sdk/blob/main/docs/contract-payment-provider.md) when changing lease, currency, provider or failure handling.
