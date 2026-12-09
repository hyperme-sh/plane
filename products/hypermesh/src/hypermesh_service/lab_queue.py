"""Queue one lab soak (and optional weight-pull job) on a ready lab host.

Control-plane intake calls this after fit-filtering crawl metadata. Does not
download weights. Does not invent digests. Catalog tagging stays on the lab
scorecard path.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, datetime

from fastapi import HTTPException

from hypermesh_service.domain.models import (
    CatalogEntry,
    CatalogOrigin,
    CertJob,
    Device,
    placement_blocked,
    JobKind,
    JobStatus,
)
from hypermesh_service.host_certification import (
    enqueue_lab_envelope_job,
    ready_lab_devices,
)
from hypermesh_service.lab_pull_disk import pull_exceeds_reported_disk
from hypermesh_service.store import HypermeshStore

NO_READY_LAB = "no ready lab host for class"
NO_DISK_FOR_LAB = "no lab host has disk for this weight"
CLASS_ID_REQUIRED = "class_id is required"
CATALOG_ID_REQUIRED = "catalog_id is required"

_CATALOG_ID_RE = re.compile(r"[^a-z0-9._-]+")


def normalize_catalog_id(raw: str) -> str:
    text = (raw or "").strip().lower().replace("/", "-").replace(" ", "-")
    text = _CATALOG_ID_RE.sub("-", text).strip("-._")
    return (text or "artifact")[:64]


def ensure_catalog_stub(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    *,
    catalog_id: str,
    class_id: str,
    artifact_name: str,
    file_hash: str | None = None,
    quant: str | None = None,
    format: str | None = "gguf",
    runtime: str | None = None,
    admission_id: uuid.UUID | None = None,
    size_bytes: int | None = None,
    image_ref: str | None = None,
    advertised_context: int | None = None,
    onboarding_source_ref: str | None = None,
) -> CatalogEntry:
    """Draft catalog row for a soak. Not certified until a lab scorecard tags it."""

    key = normalize_catalog_id(catalog_id)
    existing = store.catalog_for(tenant_id).get(key)
    if existing is not None:
        updates: dict[str, object] = {}
        if admission_id is not None and existing.class_id != class_id:
            raise HTTPException(409, "Catalog class differs from admission")
        for field, value in (("image_ref", image_ref), ("advertised_context", advertised_context),
                             ("onboarding_source_ref", onboarding_source_ref)):
            current = getattr(existing, field)
            if value is not None and current not in (None, value):
                raise HTTPException(409, "Catalog workload pin differs")
            if value is not None and current is None:
                updates[field] = value
        if file_hash and not existing.file_hash:
            updates["file_hash"] = file_hash[:256]
        if quant and not existing.quant:
            updates["quant"] = quant[:32]
        if runtime and not existing.runtime:
            updates["runtime"] = runtime[:64]
        if admission_id is not None and file_hash is not None and existing.file_hash not in (None, file_hash):
            raise HTTPException(409, "Catalog artifact pin differs")
        if admission_id is not None:
            if existing.admission_id not in (None, admission_id):
                raise HTTPException(409, "Catalog already binds another admission")
            if existing.admission_id is None:
                updates["admission_id"] = admission_id
        if size_bytes is not None and size_bytes >= 0 and existing.size_bytes != size_bytes:
            updates["size_bytes"] = size_bytes
        if updates:
            existing = existing.model_copy(update=updates)
            store.catalog_for(tenant_id)[key] = existing
        return existing
    row = CatalogEntry(
        id=key,
        tenant_id=tenant_id,
        artifact_name=(artifact_name or key)[:120],
        class_id=class_id,
        file_hash=(file_hash or None),
        quant=quant,
        format=format,
        runtime=runtime,
        certified=False,
        tokens_per_sec=None,
        per_1k_token_cents=15,
        loaded_hour_min_cents=400,
        origin=CatalogOrigin.LAB,
        admission_id=admission_id,
        size_bytes=size_bytes if size_bytes is not None and size_bytes >= 0 else None,
        image_ref=image_ref, advertised_context=advertised_context,
        onboarding_source_ref=onboarding_source_ref,
    )
    store.catalog_for(tenant_id)[key] = row
    return row


def admission_workload(store,tenant_id,class_id,file_hash,source_ref,size_bytes,runtime):
    """Runtime authority comes from the reviewed class reference, never the upload."""
    from hypermesh_service.core_suite import resolve_core_suite
    from hypermesh_service.onboarding_certification import source_ok
    from hypermesh_service.runtime_images import runtime_image_ok
    reference=store.catalog_for(tenant_id).get(resolve_core_suite(class_id)[1])
    if (reference is None or reference.class_id!=class_id or not runtime_image_ok(reference.image_ref or '')
            or reference.runtime!='nvidia' or runtime not in (None,reference.runtime)
            or type(reference.advertised_context) is not int or not 512<=reference.advertised_context<=131072
            or not re.fullmatch(r'sha256:[a-f0-9]{64}',file_hash or '')
            or not source_ok(source_ref) or type(size_bytes) is not int or size_bytes<=0):
        raise HTTPException(409,'Admission requires complete reviewed class runtime and immutable artifact pins')
    return dict(image_ref=reference.image_ref,advertised_context=reference.advertised_context,
                onboarding_source_ref=source_ref)


def _pending_lab_pull(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    catalog_id: str,
) -> CertJob | None:
    pending = [
        job
        for job in store.jobs_for(tenant_id).values()
        if job.kind is JobKind.LAB_PULL
        and job.device_id == device_id
        and job.catalog_id == catalog_id
        and job.status is JobStatus.PENDING
    ]
    pending.sort(key=lambda job: job.created_at)
    return pending[0] if pending else None


def enqueue_lab_pull_job(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device: Device,
    catalog_id: str,
    file_hash: str | None = None,
    source_ref: str | None = None,
    persist: bool = True,
) -> CertJob:
    """Represent a host weight pull. No download on the plane. Fail-closed on host.

    ``file_hash`` carries the pinned content hash (``sha256:…``). A pull has no
    runtime image, so ``image_ref`` stays empty. ``source_ref`` is the trusted
    fetch pin (``repo@rev/file``) the host agent downloads from — never the crawler.
    """

    if not device.lab:
        raise HTTPException(status_code=422, detail="lab pull requires a lab device")
    key = normalize_catalog_id(catalog_id)
    existing = _pending_lab_pull(store, tenant_id, device.id, key)
    if existing is not None:
        return existing
    pin = (file_hash or "").strip() or None
    source = (source_ref or "").strip() or None
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        device_id=device.id,
        kind=JobKind.LAB_PULL,
        catalog_id=key,
        file_hash=pin or None,
        source_ref=source or None,
        runtime="nvidia",
        created_at=datetime.now(UTC),
    )
    if persist:
        store.jobs_for(tenant_id)[job.id] = job
    return job


def _reuse_pending_soak(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    class_id: str,
    catalog_id: str,
) -> tuple[Device, CertJob, CertJob | None] | None:
    """Find the pending assignment for this catalog soak.

    An active paying lease is not reused. Automatic queueing does not
    preempt that lease.
    """

    reserved = store.reserved_lab_devices(tenant_id)
    for device in store.devices_for(tenant_id).values():
        if (device.id in reserved or not device.lab or not device.enrolled
                or device.archived_at is not None or placement_blocked(device) or device.class_id != class_id):
            continue
        if store.active_lease_on_device(tenant_id, device.id) is not None:
            continue
        soaks = [
            job
            for job in store.jobs_for(tenant_id).values()
            if job.kind is JobKind.PATH_B
            and job.device_id == device.id
            and job.catalog_id == catalog_id
            and job.status is JobStatus.PENDING
        ]
        if not soaks:
            continue
        soaks.sort(key=lambda job: job.created_at)
        return device, soaks[0], _pending_lab_pull(store, tenant_id, device.id, catalog_id)
    return None


async def queue_lab_soak_for_class(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    class_id: str,
    catalog_id: str,
    artifact_name: str | None = None,
    file_hash: str | None = None,
    quant: str | None = None,
    runtime: str | None = "nvidia",
    source_ref: str | None = None,
    enqueue_pull: bool = True,
    admission_id: uuid.UUID | None = None,
    size_bytes: int | None = None,
) -> tuple[Device, CertJob, CertJob | None]:
    """Pick one ready lab host for the class and enqueue soak (+ optional pull).

    Tester-upload quarantine soaks pass ``admission_id`` so soak completion
    can be tied back to the AIuditor admission row. Crawl/lab-discovered
    packs leave ``admission_id`` None.
    """

    cid = (class_id or "").strip()
    cat = normalize_catalog_id(catalog_id)
    if not cid:
        raise HTTPException(status_code=400, detail=CLASS_ID_REQUIRED)
    if not cat:
        raise HTTPException(status_code=400, detail=CATALOG_ID_REQUIRED)
    store.reload_host_eligibility(tenant_id, tables=("catalog", "jobs", "leases"))
    reused = _reuse_pending_soak(store, tenant_id, cid, cat)
    if reused is not None and admission_id is not None:
        from hypermesh_service.lab_reports import unbound_admission_job
        device, old_job, old_pull = reused
        entry = store.catalog_for(tenant_id).get(cat)
        if (unbound_admission_job(store, tenant_id, old_job) and entry is not None
                and entry.admission_id == admission_id and entry.file_hash == file_hash):
            # Incomplete bindings cannot publish a verdict for this admission.
            for job in (old_job, old_pull):
                if job is not None:
                    store._persist.compare_and_set_job_result(tenant_id, job.id, {
                        "status": "failed", "completed_at": datetime.now(UTC),
                        "dispatch_skip_reason": "Certification assignment lacked admission binding",
                    })
            store.reload_host_eligibility(tenant_id, tables=("jobs",))
            reused = None
    if reused is not None:
        device, _soak, pull = reused
        binding = _soak.lab_binding or {}
        if (binding.get("admission_id") != (str(admission_id) if admission_id else None)
                or (file_hash is not None and binding.get("file_hash") != file_hash)
                or (quant is not None and binding.get("quant") != quant)
                or (runtime is not None and binding.get("runtime") != runtime)):
            raise HTTPException(409, "Pending lab run binds another artifact or admission")
        if enqueue_pull and pull is not None and pull_exceeds_reported_disk(
            store,
            device,
            catalog_id=cat,
            size_bytes=size_bytes,
        ):
            raise HTTPException(status_code=409, detail=NO_DISK_FOR_LAB)
        return reused
    ready = ready_lab_devices(store, tenant_id, cid)
    if not ready:
        raise HTTPException(status_code=409, detail=NO_READY_LAB)
    workload = (admission_workload(store,tenant_id,cid,file_hash,source_ref,size_bytes,runtime)
                if admission_id is not None else {})
    saw_disk_block = False
    for device in ready:
        if store.active_lease_on_device(tenant_id, device.id) is not None:
            continue
        if enqueue_pull and pull_exceeds_reported_disk(
            store,
            device,
            catalog_id=cat,
            size_bytes=size_bytes,
        ):
            saw_disk_block = True
            continue
        ensure_catalog_stub(
            store,
            tenant_id,
            catalog_id=cat,
            class_id=cid,
            artifact_name=artifact_name or cat,
            file_hash=file_hash,
            quant=quant,
            runtime=runtime,
            admission_id=admission_id,
            size_bytes=size_bytes,
            **workload,
        )
        # Commit the pull and soak together. Pending jobs reserve the lab host.
        pull = enqueue_lab_pull_job(
            store, tenant_id=tenant_id, device=device, catalog_id=cat,
            file_hash=file_hash, source_ref=source_ref, persist=False,
        ) if enqueue_pull else None
        soak = enqueue_lab_envelope_job(
            store, tenant_id=tenant_id, device=device, catalog_id=cat,
            runtime=runtime, persist=False,
        )
        jobs = (pull, soak) if pull is not None else (soak,)
        if store.reserve_lab_jobs(device, jobs):
            return device, soak, pull
    if saw_disk_block:
        raise HTTPException(status_code=409, detail=NO_DISK_FOR_LAB)
    raise HTTPException(status_code=409, detail=NO_READY_LAB)
