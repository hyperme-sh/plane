# Demand-driven model catalog and host cache

Implemented: AIuditor discovery records candidate metadata and fit estimates;
ordinary daily and HTTP-triggered crawls do not enqueue downloads or benchmarks.
Repository revisions resolve to immutable commits. The reviewed qualification
workflow selects its suite model, while leases select the renter's catalog entry.
There is no requirement for every discovered model to exist on every host.

Lease-start jobs persist their model SHA-256, expected byte size, source reference,
and existing runtime image pin. Catalog changes after job creation do not change
those download inputs. Approved certification jobs also receive the configured
source. The host downloads only when a requested artifact is missing from its
verified content-addressed cache.

Hosts own their disk quota, reserve and pinned model hashes. Heartbeat
`model_cache_available_bytes` reports admission capacity after protected files and
free-disk reserve. The plane rejects a cold offer larger than that capacity before
payment. Reported `model_cache_hashes` let an exact cache hit proceed without
another disk allocation, including owner-pinned files. Hosts
still enforce local quota and fresh fit checks because telemetry can age between
selection and dispatch. Older hosts that omit capacity retain existing disk-fit
behavior until upgraded.

The additive Hypermesh owner migration stores capacity and frozen job artifacts.
Deploy Spanopticon (including AIuditor and migrations) before the companion host
release. Resume the AGX installer, approve its storage quota, and run the existing
qualification workflow. Verify a cache hit causes no second download and inspect
an approved lease's startup. Physical checks remain pending. Existing historical
jobs and measurement records are retained; discovery does not grant certification
or selling authority. Operator-approved lab scheduling remains an explicit path.

The host implementation and controls are documented in hypermesh-host's
`docs/model-cache.md`. Content identity is independent of its source location;
Hugging Face is the current source and our own blob-cache serving is future work.
This work changes model placement and acquisition, not billing rules.

CI runs the full workspace suite for shared changes, including owner migrations.
Product-only changes retain their focused suites.
