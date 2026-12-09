# Organization self-use transfer

The extracted plane predates intervening financial features. This port retains
its existing financial path and adds only self-use membership, bounded leases,
contention checks, restart recovery, receipt classification and the no-payout
boundary. The source's zero-delivery self-use close behavior already follows
from this owner's existing zero-delivery branch. No fee-aware checkout or
captured-payment features were imported. The self-use test asserts that the
existing processing-fee policy stays absent, rather than referring to later
financial model fields which this owner does not define.

The monorepo SDK-file assertion is adapted to the extracted owner's generated
OpenAPI. Its three bearer-protected membership operations and descriptions are
still asserted. A test-only payment client fails every operation; it never
simulates successful money. The same transferred tests execute with the real
billing extension absent in the anonymous lane.

Both source and installed-artifact lanes run the 17 self-use lifecycle cases and
four PostgreSQL membership/immutability/contention cases. The anonymous lane
runs these plus the nine core boundaries against source, wheel and rebuilt
sdist, using public pinned dependencies and fresh credential-free HOME/cache.
PostgreSQL is disposable test infrastructure; the suite does not apply migrations
to a deployed database. Fake contract/host fixtures remain test fixtures and are
not a complete operator-managed workload acceptance claim.

Public database and identity revisions are explicitly pinned in the project and
lock. Retained consumer declarations are overridden only for the two documented
old immutable pins; unknown substitution remains rejected. Exact-source fixture
wheels are rebuilt and hashed, with no billing repository changes.

Correction to the preceding evidence record: fetching the exact old database
revision `95ef61433374274f4a4fc287e15982be6357e1cc` and inspecting its retained
wheel confirms it already contained `0073_organization_self_use.py`. The runtime
transfer was missing, not that schema. The newer public database revision is
still adopted, but no new self-use migration or version is invented here.

A complete public operator-managed run still needs a real public contract authority
and end-to-end host/gateway qualification; absent authority continues to deny.
