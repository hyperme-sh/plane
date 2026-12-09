# Configured runtime channels

Runtime profiles and private admission targets use `runtime_image: repo:tag`.
Plane approves its seeded workload repository, `ghcr.io/hyperme-sh/llama-runtime`.
Deployments can approve additional repositories with
`HYPERMESH_RUNTIME_IMAGE_REPOSITORIES`, a JSON list of unique repository names.
An unset or empty list allows only the seeded repository. Runtime selection
rejects malformed lists and references to unapproved repositories.
The seeded TEST workload follows `ghcr.io/hyperme-sh/llama-runtime:test`.
On startup, the AGX and NX catalog seeds replace the previous default runtime
reference with that tag.

Certification, lab admission, and agent dispatch require approved runtime tags.
Plane stores private admission runtime references as `runtime_image`. The
AIuditor authority and Host grant protocols retain their established field names
and carry the validated tag. The migration updates existing Plane admission
records that already use tags and preserves their authority hashes.

Running TEST services follow their moving channels. OCI digests may be recorded
with build or benchmark provenance. Runtime selection rejects digest references.
Model file hashes and configuration hashes still bind the model bytes and
configuration.

## Plane service images

Hosted TEST selects `ghcr.io/hyperme-sh/plane/runtime:test`. Operator-managed
TEST selects `ghcr.io/hyperme-sh/plane/core:test`, which contains the
billing-free core and supports anonymous pulls from GHCR. Each moving `test` tag
advances from its own successful qualification of current `main`. Older queued
builds can retain their qualification tags without advancing TEST.

An owner-authorized stable publication selects the qualified core from the same
source revision as the runtime and publishes the core on the exact version tag
(`vMAJOR.MINOR.PATCH`) and the minor line (`vMAJOR.MINOR`). Use tags when pulling
these images. The recorded manifest digest confirms what each tag resolved to.

Core-only releases use the image version declared by `CORE_VERSION` in
`Dockerfile.core`. To qualify a branch on demand, dispatch **Public dependency
core qualification** on that branch.
The run retains the audited OCI archive and its commit and manifest digest for
seven days. Automatic registry publication remains confined to pushes to main.

For an authorized release, **Publish Plane stable runtime** takes a single
`version`. Use `vX.Y.Z` for the hosted runtime and Core, or `core/vX.Y.Z` for
Core alone. The publisher resolves the Git tag, finds qualification for that
commit, and verifies the recorded digest and image revision before publishing
the version and minor tags. A replay verifies an existing version against that
same qualification and preserves a newer minor tag. The moving `core:test`
channel continues to follow qualified main.
