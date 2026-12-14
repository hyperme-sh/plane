# Container release policy

Merges to main allocate the next patch in the frozen major.minor in
`VERSION`. The hosted image publishes to GHCR and ACR under the immutable
`vX.Y.Z` tag and advances `latest`. Infra's scheduled TEST rollout resolves the
channel to a published semver tag. Core publishes the same version to GHCR and
maintains its self-hosting aliases under the separate distribution policy.

CI verifies published bytes and reports image digests for diagnostics. Source
package versions and version-policy checks remain in place. Manual tag and
release operations and production promotion require explicit owner authorization.

Both runtime variants use the configured Payment owner HTTP API. Public
image and source publication require dependency visibility and owner
LICENSE/NOTICE checks. See [the source boundary](public-core-boundary.md).
The private hosted image follows its own distribution policy.

Pull requests run the same package
qualification jobs as main (lock check, installed wheel/sdist contracts, and local
image build) without registry publication; see [public-core-boundary](public-core-boundary.md).
Package jobs install wheels built from the locked public libraries and do
not mint repository-scoped dependency read tokens.
Integration/e2e runs in the scheduled nightly batch. Human review,
branch-protection or deployment-approval gates must not be added without an
explicit user request.

Preparation records a digest for the complete owner archive and for each of
its two workspace wheels. The complete-archive hash verifies the downloadable artifact.
