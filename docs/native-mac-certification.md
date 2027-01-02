# Native Mac certificate evaluation

Apple silicon certificates use `POST /api/v1/hypermesh/agent/onboarding/native-certification/plan`
and `/result`. These are registered-device authenticated operations, bound to the
current tenant, device, inventory epoch and completed registration, with the same owner/banned-host
checks as inactive Jetson onboarding. The experimental Darwin class remains TEST
only and paused after evaluation. This does not authorize selling or activation.

## Configure a reference and runtime

Before planning, configure one independently reviewed AIuditor suite member for
`darwin-arm64-lab` and a `measurement_verified=true`, fitting envelope whose runtime
is `metal-llama-bench-depth-v1`. Its file hash, full context and positive decode
rate must describe the native llama-bench depth protocol: three independent Metal
loads, 32 generated tokens at depth `context - 32`, on `MTL0`, GPU layers 99. This
protocol is distinct from Jetson HTTP measurements. Publish/review the reference
through AIuditor's existing authorized reference workflow. Local collector reports
cannot approve their own reference. An unsupported/unverified reference blocks
certificate issuance, while independent local collection remains available.

Configure a native GGUF catalog entry for that class and suite catalog, with the
same runtime, hash and context, an immutable allowlisted model source and exact
size. Configure `HYPERMESH_NATIVE_METAL_POLICY` as JSON containing
`runtime_sha256` (64 hex characters for the reviewed llama-bench executable),
`collector_commit` (40 hex characters for the reviewed host source), and optionally
`device: "MTL0"`. Pins must come from reviewed artifacts; this document does not
supply a fabricated reference or deployment configuration. Native thermal-policy
references are refused until the protocol can produce matching measurements.

## Run and evaluate

Use the companion host CLI's `plan-certification --registration-plan-sha SHA
--plan /private/directory/native-plan.json`. The directory must be mode 0700. The
CLI retains the request ID before contacting Plane, and prints the frozen workload
and local plan digest after the authenticated response. Review those pins, then
run `certify-agent --plan /private/directory/native-plan.json --approve-plan SHA
--model-file /path/model.gguf --runtime-file /path/llama-bench --artifact-dir
/private/directory/reports --run`.

The CLI verifies the current saved registration and installed configuration,
requires unloaded host services and no lease, and checks model/runtime hashes,
collector revision, hardware and inventory before and after the workload. It
keeps the complete local report private. Submission carries only the bounded
measurement proof, without local file paths, credentials or raw benchmark output.
A lost upload is retried with the same retained evidence and run; it does not
rerun the model. Expired plans cannot start new measurements. Independent local
`measure-certification` / `certify-agent` collection still works without enrollment.

Plans expire after one hour. Evaluation rechecks current model/runtime/reference
pins, holds, jobs, leases, enrollment and inventory. Three nonoverlapping fresh
full-context samples must all fit the reviewed class band. Changed/replayed or
incomplete evidence is refused. A completed run is immutable; an identical authenticated retry
returns its historical outcome without consulting a live reference or reissuing a
certificate. When inventory, reference or runtime pins invalidate an unfinished
native run, a new plan supersedes that run and retains a cancellation receipt;
unchanged pending runs and other onboarding purposes remain protected. A genuine failed
native run may be retried with a new plan; unrelated suspensions remain blocked.

A successful transaction records the inventory-bound certificate, completed
compact job with `result_effects_completed_at`, and matching nonsustained
scorecard together. A class-band failure records a failed job and measurement
scorecard without a certificate. The certificate uses the existing 24-hour
freshness policy. Darwin automatic renewal and activation remain separate work;
the current implementation provides explicit inactive-host certification, not a background Mac agent
renewal runner. Existing experimental placement restrictions remain in force.

Measurements are authenticated host reports, not hardware attestation, sustained
performance qualification, tunnel acceptance or memory-protection qualification.
`physical_acceptance` remains false. No release, tag or deployment is implied.

The operator inventory recognizes an issued native certificate independently of
remote-window and activation eligibility, so the portal can show its real status.

## First reference on an empty suite

An inactive registered Mac can request a native plan with `first_reference=true`
after Infra has provisioned the pinned catalog and suite in TEST. The plan
freezes runtime, collector and inventory as for an ordinary native plan. It
accepts three fresh, full-depth Metal samples without a pre-existing rate. A
program operator reviews and publishes that specific run from Benchmark review.
Publication creates the first AIuditor envelope and refuses to replace another
reference. A separate ordinary native plan evaluates a fresh run and issues the
device certificate. An expired candidate can be replaced via a new native plan
from the host.

## Strix Halo dispatch contract

The managed Halo aliases have individual hardware classes. The declared TEST
catalog can use the common `amd-halo-vulkan-lab` class while the dispatch
manifest still identifies the underlying 395 or 495 GPU. The Linux runtime
checks that GPU against its raw Vulkan report before retaining the samples.

A managed Halo assignment needs the current enrolled device binding, an
inventory epoch, a paused idle host, and a pinned Vulkan model, collector and
executable. A shared TEST/production machine also needs a durable slot
reservation that remains held through sampling and cleanup. The existing
container certification queue refuses these classes. The native assignment
transport must carry its own reservation identity and completion handling.
