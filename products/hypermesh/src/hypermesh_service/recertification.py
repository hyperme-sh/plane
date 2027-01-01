"""Daily compact certification bound to a changing host software inventory."""
from contextlib import contextmanager
import os
from datetime import UTC, datetime, timedelta
import uuid

from fastapi import HTTPException

from hypermesh_service.domain.models import CertJob, JobKind, JobStatus, PathBState, PlaneRole, offers_model_lease

from hypermesh_service.domain.models import placement_blocked

CERT_MAX_AGE = timedelta(hours=24)
CERT_KINDS = {JobKind.PATH_B, JobKind.COMPACT_CERT}


def certification_current(device, *, now=None):
    # Additive rollout: older agents retain their existing policy until first
    # inventory. A managed host can never downgrade by omitting the field.
    if getattr(device, "observed_environment_hash", None) is None:
        return os.environ.get("HYPERMESH_REQUIRE_ENVIRONMENT_CERTIFICATION") != "1"
    now = now or datetime.now(UTC)
    return bool(
        device.observed_environment_hash
        and device.certified_environment_hash == device.observed_environment_hash
        and device.path_b_state == PathBState.GREEN
        and device.last_path_b_at is not None
        and timedelta(0) <= now - device.last_path_b_at
    )


def reboot_certification_current(device, *, now):
    """Never use legacy inventory fallback or an aged green verdict to release a reboot hold."""
    return bool(device.observed_environment_hash and certification_current(device, now=now)
                and now - device.last_path_b_at < CERT_MAX_AGE)


def certified_seller_filter(device, now):
    """SQL counterpart of green status plus certification_current for fleet counts."""
    from sqlalchemy import and_, or_
    from hypermesh_service.domain.models import MARKETPLACE_SELL_STATES

    inventory = and_(
        device.observed_environment_hash.is_not(None),
        device.observed_environment_hash != "",
        device.certified_environment_hash == device.observed_environment_hash,
        device.last_path_b_at <= now,
    )
    if os.environ.get("HYPERMESH_REQUIRE_ENVIRONMENT_CERTIFICATION") != "1":
        inventory = or_(device.observed_environment_hash.is_(None), inventory)
    return and_(device.sell_state.in_(MARKETPLACE_SELL_STATES),
                device.path_b_state == PathBState.GREEN, inventory)


def observe_environment(device, reported, *, now=None):
    if reported is None and device.observed_environment_hash is None:
        return device
    observed = reported or ""
    changes = {"observed_environment_hash": observed}
    if observed != device.observed_environment_hash:
        changes["environment_changed_at"] = now or datetime.now(UTC)
        changes["certified_environment_hash"] = None
    return device.model_copy(update=changes)


@contextmanager
def certification_slot(store, device):
    """Serialize inventory, samples and results across replicas, without waiting."""
    key = f"recertification:{device.id}"
    if not store.try_tenant_job_lock(device.tenant_id, key):
        raise HTTPException(429, "Certification update in progress", headers={"Retry-After": "1"})
    try:
        store.reload_host_eligibility(device.tenant_id, tables=("jobs", "leases", "scorecards"))
        yield
    finally:
        store.release_tenant_job_lock(device.tenant_id, key)


async def renew_if_due(store, device, *, now, program=None, prefer_series=False):
    from hypermesh_service.experimental_classes import DARWIN_LAB_CLASS_ID, HALO_VULKAN_CLASS_ID
    from hypermesh_service.certification_convergence import (
        class_certification_supported,
        prepare_device_cert_convergence,
        renewal_job_identity,
        retry_backoff_ready,
        retry_generation_for_device,
    )
    # A Halo benchmark must run in a window that excludes production work.
    if device.class_id in {DARWIN_LAB_CLASS_ID, HALO_VULKAN_CLASS_ID}:
        return
    if device.observed_environment_hash is None or device.role is not PlaneRole.HOST or not offers_model_lease(device.host_type) or device.archived_at is not None:
        return
    if not class_certification_supported(device.class_id):
        return
    prepare_device_cert_convergence(store, device, now=now)
    device = store.devices_for(device.tenant_id).get(device.id, device)
    store.reload_host_eligibility(device.tenant_id, tables=("jobs", "leases"))
    jobs = store.jobs_for(device.tenant_id)
    current_pending = False
    catalog_rows = store.catalog_for(device.tenant_id)
    for job in list(jobs.values()):
        if job.device_id != device.id or job.kind not in CERT_KINDS:
            continue
        if job.status is JobStatus.PENDING:
            entry = catalog_rows.get(job.catalog_id)
            model_changed = (
                job.kind is JobKind.COMPACT_CERT and job.lab_binding is None and job.file_hash
                and (entry is None or entry.class_id != device.class_id or entry.file_hash != job.file_hash)
            )
            if job.environment_hash == device.observed_environment_hash and job.environment_hash and not model_changed:
                current_pending = True
                continue
            job = job.model_copy(update={
                "status": JobStatus.FAILED, "completed_at": now,
                "dispatch_skip_reason": ("Certification inputs changed before completion" if model_changed
                                         else "Software changed before certification completed"),
            })
            jobs[job.id] = job
        elif not (job.status is JobStatus.FAILED and job.result_effects_completed_at is None
                  and job.dispatch_skip_reason in {
                      "Software changed before certification completed",
                      "Certification assignment timed out",
                      "Certification inputs changed before completion",
                  }):
            continue
        jobs[job.id] = job.model_copy(update={"result_effects_completed_at": now})
    device = store.devices_for(device.tenant_id).get(device.id, device)
    from hypermesh_service.sustained_certification import capable, automatic_renew
    required_protocol = device.required_certification_protocol
    if required_protocol and not capable(store, device, now):
        return
    if capable(store, device, now):
        from hypermesh_service.program_client import resolve_program_client
        sustained = await automatic_renew(
            store, device, now=now, program=resolve_program_client(program), prefer_series=prefer_series,
        )
        # A declared capable lab must not publish a legacy reference while
        # sustained qualification is cooling down or its owner is unavailable.
        if sustained is not None or device.lab or required_protocol:
            return
    from hypermesh_service.benchmark_matrix import FLEET_ONLY
    # Fleet-only classes must not consume an AGX fallback before their plan.
    if device.class_id in FLEET_ONLY:
        return
    if current_pending or certification_current(device, now=now) or not device.observed_environment_hash or placement_blocked(device):
        return
    # Renewal is non-preemptive: a live lease keeps capacity until its stop is durable.
    if occupied_for_certification(store, device):
        return
    if not retry_backoff_ready(device, jobs, now=now):
        return
    from hypermesh_service.program_client import LocalProgramClient, pick_core_suite
    client = program or LocalProgramClient()
    suite, catalog = await pick_core_suite(client, tenant_id=device.tenant_id, class_id=device.class_id)
    kind = JobKind.COMPACT_CERT
    if device.lab:
        initial_lab = any(j.device_id == device.id and j.kind is JobKind.PATH_B
                          and j.environment_hash is None for j in jobs.values()) and not any(
            j.device_id == device.id and j.kind is JobKind.PATH_B and j.environment_hash
            and j.status is JobStatus.PASSED for j in jobs.values())
        envelope = await client.envelope_for(tenant_id=device.tenant_id, class_id=device.class_id, catalog_id=catalog)
        if initial_lab or envelope is None:
            kind = JobKind.PATH_B
            from hypermesh_service.domain.models import resolve_path_b_suite_id, THIN_SUITE_ID
            hw = store.classes_for(device.tenant_id).get(device.class_id)
            suite = resolve_path_b_suite_id(device.class_id, hw.path_b_suite_id if hw else None, THIN_SUITE_ID)
    store.reload_host_eligibility(device.tenant_id, tables=("leases",))
    if occupied_for_certification(store, device):
        return
    generation = retry_generation_for_device(device, jobs, now=now)
    while True:
        job_id = renewal_job_identity(
            device, kind=kind, now=now, retry_generation=generation
        )
        existing = jobs.get(job_id)
        if existing is None:
            break
        if existing.status is JobStatus.PENDING:
            return
        if existing.status in {JobStatus.PASSED, JobStatus.FAILED}:
            generation += 1
            continue
        break
    from hypermesh_service.lab_reports import binding_for_job
    entry = catalog_rows.get(catalog)
    if entry is not None and entry.class_id != device.class_id:
        entry = None
    binding = binding_for_job(device.tenant_id, device, entry) if kind is JobKind.PATH_B else None
    jobs[job_id] = CertJob(
        lab_binding=binding,
        source_ref=entry.onboarding_source_ref if binding else None,
        size_bytes=entry.size_bytes if binding else None,
        file_hash=entry.file_hash if entry else None,
        image_ref=entry.image_ref if binding else None,
        runtime=entry.runtime if binding else None,
        id=job_id, tenant_id=device.tenant_id, device_id=device.id,
        environment_hash=device.observed_environment_hash,
        kind=kind, suite_id=suite, catalog_id=catalog, created_at=now,
    )


def scorecard_fresh(device, row, *, now=None):
    if row.source_repo is not None:
        return False  # Historical imports carry provenance, never live certification.
    if device is None or getattr(device, "observed_environment_hash", None) is None:
        return None
    now = now or datetime.now(UTC)
    return bool(certification_current(device, now=now)
                and row.environment_hash == device.certified_environment_hash
                and timedelta(0) <= now - row.recorded_at)


def occupied_for_certification(store, device):
    """Match capacity ownership, including suspended resident workloads.

    A closing suspension releases capacity only after the same durable stop,
    revocation and detachment proofs required by payment acceptance.
    """
    from hypermesh_service.domain.models import LeaseStatus
    store.reload_host_eligibility(device.tenant_id, tables=("leases",))
    rows = [lease for lease in store.leases_for(device.tenant_id).values()
            if lease.device_id == device.id]
    if any(lease.status in {LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE} for lease in rows):
        return True
    suspended = [lease for lease in rows if lease.status is LeaseStatus.SUSPENDED]
    if not suspended:
        return False
    if any(lease.close_requested_at is None for lease in suspended):
        return True
    snapshot = store._persist.load_rows_snapshot(("jobs", "tickets", "revoked_tickets", "tunnels"), device.tenant_id)
    revoked = {str(payload.get("lease_id") or key) for key, payload in snapshot["revoked_tickets"].items()}
    for lease in suspended:
        lid = str(lease.id)
        stop_ready = any(str(row.get("lease_id")) == lid and str(row.get("device_id")) == str(device.id)
                         and row.get("kind") == "lease_stop" and row.get("status") == "passed"
                         for row in snapshot["jobs"].values())
        ticket = any(str(row.get("lease_id")) == lid for row in snapshot["tickets"].values())
        attached = any(str(row.get("lease_id")) == lid and row.get("status") != "revoked"
                       for row in snapshot["tunnels"].values())
        if lid not in revoked or ticket or attached or not stop_ready:
            return True
    return False
