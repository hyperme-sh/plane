"""Request ordinary selling through the Host protocol after certification."""
from datetime import UTC, datetime
from uuid import uuid5

from hypermesh_service.domain.models import CertJob, JobKind, JobStatus, PathBState, PlaneRole, SellState
from hypermesh_service.experimental_classes import DARWIN_LAB_CLASS_ID, HALO_VULKAN_CLASS_ID
from hypermesh_service.fleet_health import device_is_heartbeat_stale
from hypermesh_service.host_certification import device_available_to_schedule
from hypermesh_service.updates.freshness import host_update_overdue

MARKER = {"default_selling": "v1"}


def resume_on_poll(store, device, job):
    """Only a full authenticated poll can receive a default resume."""
    if job is not None and (job.kind != JobKind.SELL_PAUSE or job.lab_binding != MARKER):
        return job
    if job is None and (device.sell_state != SellState.NA or device.private_host
                        or device.path_b_state != PathBState.GREEN):
        return None
    tenant = device.tenant_id
    lock = f"default-selling-{device.id}"
    if not store.try_tenant_job_lock(tenant, lock):
        return None
    try:
        return _resume_locked(store, device, job)
    finally:
        store.release_tenant_job_lock(tenant, lock)


def _resume_locked(store, device, job):
    tenant = device.tenant_id
    store.reload_host_eligibility(tenant, tables=("jobs", "leases"))
    current = store.devices_for(tenant).get(device.id)
    jobs = store.jobs_for(tenant)
    if job is not None:
        job = jobs.get(job.id)
        if (not job or job.status != JobStatus.PENDING or job.lab_binding != MARKER
                or job.device_id != device.id or job.kind != JobKind.SELL_PAUSE):
            return None
    now = datetime.now(UTC)
    if (not current or not current.enrolled or current.archived_at or current.role != PlaneRole.HOST
            or current.class_id in (DARWIN_LAB_CLASS_ID, HALO_VULKAN_CLASS_ID)
            or current.sell_state != SellState.NA or current.selling_held or current.private_host
            or current.path_b_state != PathBState.GREEN or not current.last_path_b_at
            or not device_available_to_schedule(current) or device_is_heartbeat_stale(store, current)
            or host_update_overdue(store, current) or store.active_lease_on_device(tenant, current.id)
            or current.id in store.reserved_lab_devices(tenant)
            or any(other.device_id == current.id and other.status == JobStatus.PENDING
                   and (not job or other.id != job.id) for other in jobs.values())):
        if job:
            store.claim_job_result(tenant, job.id, {"status": JobStatus.FAILED, "completed_at": now,
                                                  "dispatch_skip_reason": "Default selling no longer eligible"})
        return None
    if job:
        return job
    # A pause ending now is the existing resume command. Only the Host
    # result changes the reported posture.
    identifier = uuid5(current.id, f"default-selling/{current.last_path_b_at.isoformat()}")
    while identifier in jobs and jobs[identifier].dispatch_skip_reason == "Default selling no longer eligible":
        identifier = uuid5(identifier, "resume")
    if identifier in jobs:
        return None
    request = CertJob(id=identifier, tenant_id=tenant, device_id=current.id, kind=JobKind.SELL_PAUSE,
                      until=now, created_at=now, lab_binding=MARKER)
    jobs[identifier] = request
    return request
