# Configured runtime channels

Runtime profiles and private admission targets use `runtime_image: repo:tag`.
Plane approves its seeded workload repository, `ghcr.io/hyperme-sh/llama-runtime`.
Deployments can approve additional repositories with
`HYPERMESH_RUNTIME_IMAGE_REPOSITORIES`, a JSON list of unique repository names.
An unset or empty list allows only the seeded repository. Runtime selection
rejects malformed lists and references to unapproved repositories.
The seeded TEST workload follows `ghcr.io/hyperme-sh/llama-runtime:latest`.
On startup, the AGX and NX catalog seeds replace the previous default runtime
reference with that tag.

Certification, lab admission, and agent dispatch require approved runtime tags.
Plane stores private admission runtime references as `runtime_image`. The
AIuditor authority and Host grant protocols retain their established field names
and carry the validated tag. The migration updates existing Plane admission
records that already use tags and preserves their authority hashes.

TEST deployment resolves the moving channel to a semver tag. Runtime selection
rejects digest references. Model file hashes and configuration hashes still bind
the model bytes and configuration.

## Plane service images

Each push to main allocates the next patch in the frozen release line in
`VERSION`. The archived Plane repository already published `v0.2.0` through
`v0.2.3` to the shared registry, so the new repository starts at `v0.2.4`.
Existing local patch tags above that floor determine the next patch.

The same run publishes the hosted runtime to GHCR and ACR under the new version
and advances `latest`. It verifies the ACR mirror before notifying Infra.
Hosted TEST resolves `latest` to the corresponding semver tag for deployment.
Production uses the explicitly authorized version.

Core publishes the same semver to GHCR. Its `latest` and `vMAJOR.MINOR`
aliases remain available for self-hosting. The **Public dependency core
qualification** workflow can still check a branch on demand and retains
the audited OCI archive for seven days.

TEST startup repairs stale seeded AGX and NX tags and digest references and clears their old measurements. Explicit production promotions remain untouched. Incomplete pack entries remain unpublished drafts. Halo seeding skips the optional fixture when its repository is unavailable.
