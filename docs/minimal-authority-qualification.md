# Minimal authority and durable operator-managed preparation

The [minimal Apache-2.0 authority](https://github.com/hyperme-sh/contract-authority)
owns one-hour self-use records. Plane retains the acknowledged contract ID and
expiry and talks to the authority over HTTP. Self-host Compose uses the owner's
published `runtime:test` channel. The authority's own GitHub Actions validates
the PostgreSQL source, wheel and rebuilt distribution before publishing the
runtime image with its source revision.

Plane CI checks the Compose configuration and generated secret files, and covers
malformed owner responses, configuration failure and private-checkout separation
in all three Plane package forms. Runtime artifacts retain exact Apache license
bytes. The composed-stack probe checks HTTP fulfillment and replay across a restart.

The first restricted-role Compose startup uncovered an existing unsafe UUID cast
in Hypermesh RLS predicates. Database owner PR #30 adds a migration that makes
only the cast NULL-safe while preserving all existing predicates; 163 tests per
form pass, including empty/unknown tenant visibility and cross-tenant write denial.
The plane adopts the merged immutable database revision and its rebuilt fixture.

Anonymous uv installs also exposed a GitHub API rate-limit failure followed by
missing-revision errors, despite successful direct anonymous Git fetches of the
same commits. The public qualification and core Docker build now fetch each exact
Git revision directly, verify it, build fresh dependency wheels, and install the
locked graph. This uses no API token or private fixture substitution.

The local stack uses separate Plane and authority databases in PostgreSQL, scoped
runtime roles and an authority migration role. The enrollment-loss marker has a
separate volume. Private checkout retains its existing owner. The authority
configuration applies only to verified organization self-use.

Complete operator-managed workload acceptance is still false: public identity
onboarding, a real eligible enrolled/certified host, gateway WireGuard routing,
real inference and authenticated stop need end-to-end qualification. Health and
contract replay do not establish those results. No host fixture is promoted to
physical evidence. Existing plane history and all billing/payment owners remain
private. No new version tag or package/image release is authorized by this PR.
