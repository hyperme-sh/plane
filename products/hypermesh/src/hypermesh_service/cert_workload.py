"""Add catalog identity to the authenticated agent dispatch response.

The catalog is reloaded at dispatch. Missing pins stay missing: the host
must not substitute an unconfigured runtime or unverified local weights. The response
is a current snapshot, not a persisted certification attestation.
"""
from __future__ import annotations

from fastapi import HTTPException

from hypermesh_service.lab_reports import SUSTAINED_PROTOCOLS
from hypermesh_service.domain.models import AgentJob, CertJob, Device, JobKind
from hypermesh_service.store import HypermeshStore
from hypermesh_service.experimental_classes import HALO_VULKAN_CLASS_ID, HALO_VULKAN_PROFILE, require_experimental_admission, require_halo_capacity, require_halo_vulkan_scope
from hypermesh_service.strix_vulkan import require_legacy_cert_dispatch


def agent_workload(store: HypermeshStore, device: Device, job: CertJob) -> AgentJob:
    if job.tenant_id != device.tenant_id or job.device_id != device.id:
        raise HTTPException(403, "Job does not belong to this tenant and device")
    from hypermesh_service.fleet_benchmarks import fleet_job
    if job.kind in {JobKind.PATH_B, JobKind.COMPACT_CERT} and not fleet_job(job):
        require_legacy_cert_dispatch(device.class_id)
    try:
        payload = job.to_agent_job()
    except ValueError:
        raise HTTPException(503, "Runtime image policy is unavailable") from None
    if job.kind is JobKind.LEASE_START:
        lease = store.lease_by_id(job.tenant_id, job.lease_id)
        if lease is None or lease.device_id != device.id:
            raise HTTPException(409, "Lease start owner scope unavailable")
        if job.runtime == HALO_VULKAN_PROFILE:
            require_halo_vulkan_scope(device.class_id, self_use=lease.self_use)
            if lease.class_id != device.class_id or job.catalog_id != lease.catalog_id:
                raise HTTPException(409, "Halo Vulkan job and lease binding differ")
            require_halo_capacity(store, job.tenant_id, device.id)
            return checked(payload.model_copy(update={"runtime": "runc", "backend": HALO_VULKAN_PROFILE}))
        return payload

    if fleet_job(job) or (job.lab_binding is not None and (job.kind is JobKind.PATH_B or job.suite_id in SUSTAINED_PROTOCOLS)):
        # Calibration belongs to the queued assignment, never a mixed snapshot
        # of new catalog weights and an old runtime. Old incomplete bindings
        # keep missing values missing and require a newly queued lab run.
        binding = job.lab_binding
        vulkan = device.class_id == HALO_VULKAN_CLASS_ID and binding.get("runtime") == HALO_VULKAN_PROFILE
        if vulkan:
            require_experimental_admission(device.class_id)
        return checked(payload.model_copy(update={
            "file_hash": binding.get("file_hash"), "source_ref": binding.get("source_ref"),
            "size_bytes": binding.get("size_bytes"), "image_ref": binding.get("image_digest"),
            "runtime": "runc" if vulkan else binding.get("runtime"),
            "certification_context_tokens": binding.get("context_tokens"),
            "benchmark": {k: binding.get(k) for k in ("model_revision", "artifact", "approval")}
                if fleet_job(job) else None,
            "backend": binding.get("backend") or (HALO_VULKAN_PROFILE if vulkan else (
                "cuda-jetson" if device.class_id in {"agx-large", "nx-volume"} else "unconfigured"
            )),
        }))
    if job.kind not in {JobKind.PATH_B, JobKind.COMPACT_CERT, JobKind.LAB_PULL} or not job.catalog_id:
        return payload
    store.reload_host_eligibility(device.tenant_id, tables=("catalog",))
    catalog = store.catalog_for(device.tenant_id).get(job.catalog_id)
    if job.kind is JobKind.COMPACT_CERT and job.file_hash and (
        catalog is None or catalog.class_id != device.class_id or catalog.file_hash != job.file_hash
    ):
        raise HTTPException(409, "Certification model changed; wait for a new assignment")
    if catalog is None or catalog.class_id != device.class_id:
        # Preserve the assigned job, but never attach another class's model.
        return payload
    changes: dict[str, object] = {"size_bytes": catalog.size_bytes}
    if job.kind in {JobKind.PATH_B, JobKind.COMPACT_CERT}:
        changes["source_ref"] = catalog.onboarding_source_ref
        # Use the same context window and full-window warmup as lab qualification.
        # A short probe without this setup is not comparable to its decode baseline.
        changes["certification_context_tokens"] = catalog.advertised_context
    if job.kind is not JobKind.LAB_PULL:
        changes["file_hash"] = catalog.file_hash
    if job.kind in {JobKind.PATH_B, JobKind.COMPACT_CERT}:
        # An explicitly assigned runtime pin wins over a later catalog change.
        changes["image_ref"] = job.image_ref or catalog.image_ref
        changes["runtime"] = job.runtime or catalog.runtime
        if device.class_id == HALO_VULKAN_CLASS_ID and changes["runtime"] == HALO_VULKAN_PROFILE:
            require_experimental_admission(device.class_id)
            changes.update(runtime="runc", backend=HALO_VULKAN_PROFILE)
            return checked(payload.model_copy(update=changes))
        changes["backend"] = (
            "cuda-jetson" if device.class_id in {"agx-large", "nx-volume"}
            else "unconfigured"
        )
    return checked(payload.model_copy(update=changes))


def checked(payload: AgentJob) -> AgentJob:
    try:
        return AgentJob.model_validate(payload.model_dump())
    except ValueError:
        raise HTTPException(503, "Runtime image policy is unavailable") from None
