# Recurring certification and software changes

Plane waits for heartbeat device writes, reboot state, fleet benchmark measurements
and final benchmark results in worker threads. A concurrent job poll can then
finish its transaction and release a device or job row lock while a write waits.
The per-device certification slot stays held across the write. The heartbeat
and its health sample still commit together before Plane notifies waiters.
The write updates only heartbeat fields on the current enrollment. Retirement
or a credential change rejects a delayed report before it can store a sample.

An authenticated Host with accepted intake awaiting recertification can poll
only for its own eligible certification work. When no such work can dispatch,
`GET /api/v1/hypermesh/agent/jobs` returns HTTP 204 with an empty body.
This does not authorize ordinary work or an unassigned scorecard.

The control plane renews a host's compact certification after 24 hours or a change
in its reported software inventory. New placement and payment/start eligibility
require a current certificate for that inventory. Existing lease commitments can
finish; automatic renewal does not preempt them or change the owner's sell state.

Every inventory heartbeat records `observed_environment_hash`. A changed or lost
observation clears the accepted environment and records `environment_changed_at`.
Returning to an older inventory still requires a new run. The static `image_hash`
and loaded model hash keep their previous meanings.

A heartbeat queues one compact certification when due and idle. Initial lab
certification retains its envelope-soak purpose when inventory is first adopted;
a lab without a class envelope runs the pinned core-model soak to bootstrap it
before switching to compact renewal. Heartbeats provide
the periodic trigger; offline hosts do not receive work, and placement reads check
expiry independently of heartbeat processing. The durable job UUID incorporates
the host, tenant, observed environment, change epoch and prior certification time.
Concurrent updates use the existing cross-replica advisory-lock mechanism with a
per-device key and return a retryable 429 when busy. Persisted jobs, scorecards
and lease occupancy are refreshed under that lock; idle dispatch refreshes
occupancy again so another replica cannot hide a live commitment. Paid,
starting, active and ordinary suspended leases all occupy the host. A closing
suspension becomes idle only after its passed stop, ticket revocation/removal and
tunnel detachment are durable, matching payment capacity-release rules.
Assignments for old inventory are retired. Failed measurements use a one-hour
retry delay. A changed inventory can retry immediately. Owner closure and
supervisor posture exclude new assignments.

A certificate can pass only when its result matches both the job's assigned
inventory and the latest host observation. Compact certification additionally
requires a new timed scorecard with that exact `certification_job_id` and inventory,
recorded after job creation and inside the program's existing class envelope.
Acceptance replaces the host's measurement and `certified_environment_hash` and
updates `last_path_b_at`. A durable `result_effects_completed_at` marker is
written after event publication and any captured lease settlement succeed. Retries resume unfinished effects using the stored verdict,
original acceptance time and affected lease ID; they cannot refresh expiry or
fail a later commitment. Verdict replay checks the inventory-change epoch as well
as the hash, so an A-to-B-to-A rollback still requires a new certification run.
Completed terminal results return without repeating effects. An old
job cannot suspend or re-certify a later environment.

Inventory-bound lab requests without a catalog select the class's core model so
they execute a pinned workload. Lab scorecards follow the successful result and
are accepted for five minutes only while it remains the host's current result;
duplicate reports preserve the first measurement. Compact scorecards still
precede their verdict so the program can judge the new sample.

Compact renewal does not teach the program a new class baseline from the same
sample being judged. Catalog-wide envelopes and firmware/protection grants stay
with their existing authorities. The host's software digest is drift telemetry,
not a security attestation or permission to install software automatically.

Host status exposes observed and certified environments, the inventory change
time, `certification_fresh` and `certification_expires_at`. The scorecard list keeps
historical measurements and includes their job/environment binding and computed
`certification_fresh`; stale measurements are excluded from certified host/catalog
pairs, whose read boundary reloads persisted scorecards across replicas. Class catalog baselines remain separate from individual host measurements. Historical benchmark
imports retain their repository/content provenance and remain explicitly
uncertified; they bypass live-job evidence checks and never renew host acceptance.

## Rollout

1. Apply owner migration `hypermesh_0068_environment_cert` and deploy this API.
2. Publish the corresponding hypermesh-host agent through the signed test channel.
   It fingerprints OS/kernel, supported platform version files, the agent build,
   Debian packages and Jetson power settings on each heartbeat and checks the
   environment again around the timed certification workload.
3. Set `HYPERMESH_REQUIRE_ENVIRONMENT_CERTIFICATION=1` on the plane to require
   inventory-bound certification from every host. Older agents then cannot receive
   new placement until upgraded and qualified. During the additive rollout, an
   agent that has never reported inventory follows its existing policy; after its
   first report, missing inventory fails closed permanently.
4. Observe a software change or expiry, the idle compact job, the new scorecard and
   a fresh certificate. Verify the same flow after a plane restart and while an
   existing lease drains. Deployment and live renewal remain acceptance steps;
   local tests and a preflight pass do not constitute a certificate.

The initial inventory is scoped to the collector's documented files and package
manager. Qualification of additional hardware, firmware and accelerator stacks
must extend those probes and retain exact model/runtime identity. This change
adds no alternate release channel or binary bundle.

## Unattended TEST registration verification

The TEST fleet inventory emits one `TEST benchmark <class> <status>` line per
managed hardware class in the marketplace snapshot. It verifies the reviewed
fixture against the enrolled verifier, current catalog pointer, stored model
terms and exactly one uncancelled automatic plan for the class and bundle.
The read runs before switching tenants and works before a Host arrives.
An invalid review set blocks verification for all declared classes.
Missing reviews, stale pointers, cancelled requests and missing, duplicate or
mismatched plans remain visible without replaying requests or disclosing pins.
A current plan does not establish device enrollment or a passing scorecard.

## Observe deployed certification

After the migration/API and signed agent are deployed, run this read-only probe
inside the running Hypermesh service. Replace the name and catalog with the
existing enrolled host and reviewed model. Keep the output in a private file:

```sh
umask 077
./scripts/compose-vm.sh exec -T hypermesh-service \
  /app/.venv/bin/python -m hypermesh_service.recertification_smoke \
  --host agx64-1 --catalog REVIEWED_CATALOG_ID > certification-observation.json
```

It uses the container's existing internal credential for tenant-scoped GETs only;
credentials and raw responses are never exported. It requires a recent heartbeat,
adopted inventory, a current green certificate with the expected expiry, and a
matching job-bound timed scorecard for the selected catalog. The scorecard read
reloads persisted measurements so another API replica cannot hide a new sample.
Legacy green state, historical imports and missing deployment fields fail closed.
The probe neither queues jobs nor changes selling, software, leases or certificates.

For renewal, retain the UTC time immediately before the approved software change
or expiry experiment and pass `--after 2026-10-29T12:00:00Z` with that actual
timestamp. Both acceptance and the sample must be newer than the cutoff. To
observe persistence after an approved plane restart, rerun with the same cutoff
and compare environment, acceptance, expiry and scorecard/job fields with the
saved report. Do not restart the plane or interrupt a lease just to collect this
observation. Use the ordinary deployment and drain procedures for those actions.

The report explicitly keeps `physical_acceptance: false`. It observes the API's
certificate and matching scorecard; it does not independently attest inventory,
prove a particular job's result-effect completion, establish firmware protection,
or prove that restart, expiry and active-lease-drain experiments occurred. Record
those scenarios and their exact deployment/build identities separately.

### Managed TEST benchmark bootstrap

The initial model endpoint lists separate GGUF drafts for Jetson AGX and NX,
Apple Metal and each Halo Vulkan class. A draft carries no approval. Both
Halos use the pinned Llama 3.1 8B Q4 weights under distinct IDs and require their own
reviewed image and runtime policy. The legacy Qwen3 Vulkan source fails the
fleet publisher policy. Metal uses the native executable policy.

On the TEST Compose database, Plane reconciles the declared network-admin
fixture and reviewed inputs through the same registration service as the
administrator PUT. The public endpoint still requires interactive authority.
Only opted-in lab classes with matching drafts, runtime, workload, verifier
and bundle are eligible. A missing review, conflict or cancellation leaves
that class waiting. The normal agent poll and signed publication rules apply.
