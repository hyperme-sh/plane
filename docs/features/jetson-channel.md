## Jetson benchmark channel

For NVIDIA benchmarks on `ghcr.io/hyperme-sh/llama-runtime:latest`, Plane can omit
`approval.runtime_sha256`. Host verifies the channel and measures the running image.
Oracles signs the observed `measurement.runtime_sha256` and Plane retains it with
the scorecard. Two builds can qualify under the same revision. An explicit approval
hash still requires an exact match. Native approvals retain their existing pins.

The TEST startup fixture can replace an active pinned Jetson revision once when
all other terms match. Cancelled plans and revisions remain cancelled.

See the [shared runner contract](https://github.com/hyperme-sh/docs/blob/main/design/catalog-runners.md#jetson-benchmark-channel).
