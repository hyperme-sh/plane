"""Select lab hosts and build regular certification jobs."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import HTTPException

from hypermesh_service.strix_vulkan import require_legacy_cert_dispatch
from hypermesh_service.core_suite import resolve_core_suite
from hypermesh_service.experimental_classes import require_qualified_class
from hypermesh_service.domain.models import (
    placement_blocked,
    CertJob,
    Device,
    JobKind,
    JobStatus,
    PathBState,
    offers_model_lease,
    resolve_path_b_suite_id,
    THIN_SUITE_ID,
)
from hypermesh_service.store import HypermeshStore

if TYPE_CHECKING:
    from hypermesh_service.program_client import ProgramClient

LAB_ENVELOPE_REQUIRES_LAB = "lab envelope requires a lab device"

def device_available_to_schedule(device: Device) -> bool:
    """Require a currently certified model host.

    A supervisor host heartbeats and is not offered a weight.
    A missing host_type fails closed.
    """

    if not offers_model_lease(getattr(device, "host_type", None)):
        return False
    from hypermesh_service.recertification import certification_current
    return not (placement_blocked(device) or device.reboot_required) and certification_current(device)


def ready_lab_devices(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    class_id: str,
) -> list[Device]:
    """One-ready-lab-host selector. Never returns a renter (lab=false) box."""

    reserved = store.reserved_lab_devices(tenant_id)
    rows = [
        device
        for device in store.devices_for(tenant_id).values()
        if device.id not in reserved
        and device.lab
        and device.class_id == class_id
        and device.enrolled
        and device.path_b_state is PathBState.GREEN
        and device_available_to_schedule(device)
    ]
    rows.sort(key=lambda row: row.created_at)
    return rows


def _pending_cert_jobs(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    kind: JobKind,
) -> list[CertJob]:
    pending = [
        job
        for job in store.jobs_for(tenant_id).values()
        if job.kind is kind
        and job.device_id == device_id
        and job.status is JobStatus.PENDING
    ]
    pending.sort(key=lambda job: job.created_at)
    return pending


def require_legacy_host_protocol(device):
    if getattr(device, 'required_certification_protocol', None):
        raise HTTPException(409, "Host requires automatic sustained certification; legacy certification is unavailable")


def enqueue_lab_envelope_job(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device: Device,
    catalog_id: str | None = None,
    runtime: str | None = None,
    persist: bool = True,
) -> CertJob:
    """Lab envelope soak (``path_b``). Catalog tagging stays on the lab scorecard path."""

    require_legacy_host_protocol(device)
    require_legacy_cert_dispatch(device.class_id)
    require_qualified_class(device.class_id)
    if not device.lab:
        raise HTTPException(status_code=422, detail=LAB_ENVELOPE_REQUIRES_LAB)
    catalog_key = (catalog_id or "").strip() or None
    if catalog_key is None and device.observed_environment_hash is not None:
        # Inventory-bound certification must execute a pinned workload. A
        # suite-only request chooses the class core model instead of telemetry.
        _, catalog_key = resolve_core_suite(device.class_id)
    pending = _pending_cert_jobs(store, tenant_id, device.id, JobKind.PATH_B)
    if pending:
        if catalog_key:
            for job in pending:
                if job.catalog_id == catalog_key:
                    return job
        else:
            return pending[0]
    hw = store.classes_for(tenant_id).get(device.class_id)
    suite_id = resolve_path_b_suite_id(
        device.class_id,
        hw.path_b_suite_id if hw is not None else None,
        THIN_SUITE_ID,
    )
    from hypermesh_service.lab_reports import binding_for_job
    entry = store.catalog_for(tenant_id).get(catalog_key) if catalog_key else None
    binding = binding_for_job(tenant_id, device, entry)
    job = CertJob(
        lab_binding=binding,
        file_hash=entry.file_hash if entry else None,
        image_ref=entry.image_ref if entry else None,
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        device_id=device.id,
        suite_id=suite_id,
        environment_hash=device.observed_environment_hash,
        kind=JobKind.PATH_B,
        catalog_id=catalog_key,
        runtime=entry.runtime if entry else (runtime or "").strip() or None,
        created_at=datetime.now(UTC),
    )
    if persist:
        store.jobs_for(tenant_id)[job.id] = job
    return job


def enqueue_compact_cert_job(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device: Device,
    suite_id: str | None = None,
    catalog_id: str | None = None,
) -> CertJob:
    """Enrolled compact-cert. Core suite only. Does not walk the catalog."""

    require_legacy_host_protocol(device)
    require_legacy_cert_dispatch(device.class_id)
    require_qualified_class(device.class_id)
    pending = _pending_cert_jobs(store, tenant_id, device.id, JobKind.COMPACT_CERT)
    if pending:
        return pending[0]
    local_suite, local_catalog = resolve_core_suite(device.class_id)
    catalog_id = (catalog_id or "").strip() or local_catalog
    store.reload_host_eligibility(tenant_id, tables=("catalog",))
    entry = store.catalog_for(tenant_id).get(catalog_id)
    model_hash = entry.file_hash if entry and entry.class_id == device.class_id else None
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        device_id=device.id,
        suite_id=(suite_id or "").strip() or local_suite,
        catalog_id=catalog_id,
        file_hash=model_hash,
        environment_hash=device.observed_environment_hash,
        kind=JobKind.COMPACT_CERT,
        created_at=datetime.now(UTC),
    )
    store.jobs_for(tenant_id)[job.id] = job
    return job


async def enqueue_compact_cert_job_async(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device: Device,
    program: ProgramClient | None = None,
) -> CertJob:
    """Compact-cert with AIuditor suite membership when the program client is set."""

    require_legacy_host_protocol(device)
    require_legacy_cert_dispatch(device.class_id)
    require_qualified_class(device.class_id)
    from hypermesh_service.program_client import LocalProgramClient, pick_core_suite

    client = program if program is not None else LocalProgramClient()
    suite_id, catalog_id = await pick_core_suite(
        client, tenant_id=tenant_id, class_id=device.class_id
    )
    return enqueue_compact_cert_job(
        store,
        tenant_id=tenant_id,
        device=device,
        suite_id=suite_id,
        catalog_id=catalog_id,
    )


def enqueue_host_cert_job(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device: Device,
    suite_id: str | None = None,
    catalog_id: str | None = None,
    runtime: str | None = None,
) -> CertJob | None:
    """Pick the cert grain: lab envelope for lab boxes, compact-cert otherwise."""

    from hypermesh_service.benchmark_matrix import FLEET_ONLY
    if device.class_id in FLEET_ONLY:
        return None
    if device.lab:
        return enqueue_lab_envelope_job(
            store,
            tenant_id=tenant_id,
            device=device,
            catalog_id=catalog_id,
            runtime=runtime,
        )
    return enqueue_compact_cert_job(
        store,
        tenant_id=tenant_id,
        device=device,
        suite_id=suite_id,
        catalog_id=catalog_id,
    )


async def enqueue_host_cert_job_async(
    store: HypermeshStore,
    *,
    tenant_id: uuid.UUID,
    device: Device,
    program: ProgramClient | None = None,
    catalog_id: str | None = None,
    runtime: str | None = None,
) -> CertJob | None:
    if getattr(device, 'required_certification_protocol', None):
        from hypermesh_service.sustained_certification import capable, automatic_renew
        from hypermesh_service.program_client import resolve_program_client
        if not capable(store, device):
            return None
        return await automatic_renew(store, device, now=datetime.now(UTC), program=resolve_program_client(program))
    from hypermesh_service.benchmark_matrix import FLEET_ONLY
    if device.class_id in FLEET_ONLY:
        return None
    if device.lab:
        return enqueue_lab_envelope_job(
            store,
            tenant_id=tenant_id,
            device=device,
            catalog_id=catalog_id,
            runtime=runtime,
        )
    return await enqueue_compact_cert_job_async(
        store, tenant_id=tenant_id, device=device, program=program
    )
