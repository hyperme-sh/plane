# Container release policy

Plane service delivery uses container images. TEST follows the existing moving
TEST channel. Service contract checks cover independently updated peers.
Published runtime and core images are selected by **version or channel tags**
(`test`, authorized semver releases, main qualification tags). Exact build revisions
and image digests may appear in CI receipts or diagnostics; they are never deploy
pins and peers are not required to run matching digests.

Existing main workflows may publish their tested TEST containers. This does not
authorize public registry visibility, manual tags/releases, a stable version,
or production promotion. Those actions require the owner's specific instruction.
The public core uses the existing main TEST channel rules. For an authorized
stable version, the same workflow publishes the qualified core under the exact
version and advances its `vMAJOR.MINOR` line, preserving any newer patch already
on that line.

Versions below 0.24.0 label builds used to bring up TEST and production.
Prepare those builds from current main, including deliberate contract changes,
and qualify the current service contracts. Move toward 0.24 only after both
environments are fully operational.
Rollout admission verifies that the requested version, Plane package metadata
and candidate manifest agree. The stable runtime publisher also verifies the
qualified image against the exact source revision.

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

The Plane release tag identifies the hosted runtime and package version. Admission verifies the complete wheel and its declared package version. Preparation records the complete owner archive and wheel digests for both workspace packages. The archive does not need a checked-in list of file hashes.
