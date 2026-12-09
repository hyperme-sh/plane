# Collect measurements before evaluating certification

A host can request first-baseline qualification when the configured class
reference is missing **or unverified**. The authenticated program read still
selects the tenant/class suite and immutable model/runtime pins. An unverified
reference is not a certificate and must not prevent collecting a candidate.

`certification_program(..., allow_missing=True)` returns `missing_baseline=true`
for an absent trusted reference, with `unverified_baseline=true` when a legacy
reference exists. The host next-step flow can create the ordinary three-sample
qualification run and retain its immutable evidence. The device remains paused;
no host certificate or selling/activation authority is issued by collection.

Certificate planning without `allow_missing` continues to reject an unverified
reference. Automatic first-baseline publication cannot replace an existing
unverified reference: the separate publication path reports that measurements
were retained. Existing explicit reference-replacement semantics are unchanged.
This prevents a host from calibrating its own passing band merely by measuring.

Malformed, unauthorized or unavailable program reads do not become trusted
references or server-selected workload plans. For disconnected or not-yet-enrolled
systems, the host's `measure-certification` command collects a private local
report without any program read. That runner supports native Apple Metal and
Linux NVIDIA/CPU/HIP/Vulkan. Local measurement completion remains separate from
control-plane certificate evaluation, physical acceptance and permission to sell.

Regression coverage exercises an actual authenticated unverified-reference read,
candidate creation and evidence reporting, and proves no reference write or host
eligibility change occurs. It also verifies certificate planning still refuses
unverified references.
