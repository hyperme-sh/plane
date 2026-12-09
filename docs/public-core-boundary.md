# Neutral container preparation boundary

The Plane service and host-binding contract retain their Apache-2.0 licenses.
This does not relicense third-party dependencies. Owner LICENSE/NOTICE files travel
with the service, host-binding contract and both container variants. The neutral
accounting snapshot remains byte-identical to its recorded upstream source,
including its existing license. Exact bytes are checked in internal wheel/source
builds, installed packages and the neutral image document bundle. The core
publisher receives the already audited runtime without appending qualification
files after its scan. Installed dependency notices are copied with version/hash
checks. Source and replacement obligations apply to public redistribution. See
[release policy](release-policy.md) and [runtime channels](runtime-channels.md).

## Runtime boundary

The default runtime image carries lease pricing, platform take-rate math and
processing-fee estimates in-tree. An operator-supplied provider URL selects the
HTTP payment adapter; missing configuration refuses financial operations. Quota
accounting remains in the owned neutral package; no currency conversion or
authorization is changed.

Pull requests from this repository run the same package qualification lanes as
main, without registry publication. The **Standalone plane integration**,
**Host binding contract**, and **Owner unit and contract checks** workflows each
run their `package` job on internal PRs: `uv lock --check`, source and installed
wheel/sdist contracts (`scripts/check-package.sh` / contract `check-package.sh`),
artifact rebuild checks, and (for plane integration) a local Docker qualification
build. GHCR pushes, moving TEST channel updates, and prepared-owner retention stay
main-only.

Untrusted fork pull requests never run the guarded `package` jobs
(`github.event.pull_request.head.repo.full_name == github.repository` guard on each
`package` job). Neutral `neutral-tools` checks and the contract `contract-fixture`
job continue to run without private Git access. Package qualification installs
public dependencies from locked source revisions and builds temporary wheels under
`tests_artifacts/dependencies/`; jobs do not mint repository-scoped read tokens.

Publishing and moving TEST channel steps remain main-only and may keep their own
environment or registry credentials where already defined; those are separate from
package contract checks. Trusted main jobs build, verify and publish their own image on the same runner. Each checks the local image ID and source revision before pushing it.

The audit scans committed source and every final-image layer, checks installed
owner bytes, and inventories dependency licenses. Deleting a file in a later layer
cannot hide it from the audit. Hosted TEST continues to follow the private
`ghcr.io/hyperme-sh/plane/runtime:test`. For operator-managed deployments,
`ghcr.io/hyperme-sh/plane/core:test` follows the qualified core from
current `main`. Core CI verifies the moving tag with an anonymous pull and records
the resolved digest. Owner-authorized stable publication also makes that release's
core available on exact version and minor tags.

Public access is configured on the existing `hypermesh-plane/core` GHCR package
in its package settings. Visibility applies to the package. The hosted runtime
package uses its own access settings.

## Validation boundary

`bash scripts/check-package.sh --fixtures` runs unit/contracts by default with
`OWNER_TEST_FIXTURES=1` on CI. No private fixture may reside inside the checkout.

The central scheduled `plane-owner` lane owns the complete owner/SDK/database
contracts, public-core contracts, neutral container audit and disposable stack
checks. Its setup and cleanup remain Infra-owned. Agents do not run these suites
manually. A successful PR does not claim shared TEST readiness or deployment.

The application lock is an explicit build input. Intermediate wheels are used
inside CI and container construction, not offered as standalone service releases.
