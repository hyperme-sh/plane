"""Claim a fleet benchmark through the existing authenticated agent job poll."""

from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import and_, or_, select

from hypermesh_service.automatic_fleet import active_plans, authority, reconcile, retry_time
from hypermesh_service.certification_convergence import CERT_JOB_PENDING_MAX_AGE
from hypermesh_service.fleet_management import SUPPORTED_CLASSES
from hypermesh_service.lab_hosts import configured_network, transaction
from controlplane_identity.person_bind import uuid_from_sub
from hypermesh_service.models import (
    FleetPlan, FleetTarget, HypermeshCatalogEntry, HypermeshDevice, HypermeshJob,
    HypermeshLease, HypermeshModelValidation, HypermeshOnboardingRun,
)
from hypermesh_service.benchmark_matrix import Approval, BACKEND, checked_image, qualifies

from hypermesh_service.domain.models import placement_blocked

RECHECK = timedelta(minutes=5)
FLEET_EXPIRED = "Fleet benchmark assignment timed out"
INPUTS_CHANGED = "Certification result outside assigned environment"


def fleet_job(job):
    return bool((getattr(job, "lab_binding", None) or {}).get("fleet_plan_id"))


def claim_query(tenant, now):
    job = HypermeshJob
    return select(job.device_id).where(
        job.tenant_id == tenant, job.kind == "compact_cert", job.status == "pending",
        job.lab_binding["fleet_plan_id"].as_string().is_not(None), job.until > now,
    )


async def model_blocked(session, tenant, network, device, model_id):
    plan, target = FleetPlan, FleetTarget
    blocked = await session.scalar(select(plan.terms["action"]["blocked"].as_boolean()).join(
        target, and_(target.tenant_id == plan.tenant_id, target.network == plan.network, target.plan_id == plan.id),
    ).where(
        plan.tenant_id == tenant, plan.network == network, plan.kind == "model-block",
        target.device_id == device.id, target.owner_id == device.host_org_id,
        plan.terms["action"]["model_id"].as_string() == model_id,
    ).order_by(target.updated_at.desc(), plan.id.desc()).limit(1))
    return blocked is True


async def already_occupied(session, tenant, device, now):
    lease = HypermeshLease
    if await session.scalar(select(lease.id).where(
        lease.tenant_id == tenant, lease.device_id == device,
        or_(lease.status.in_(("paid", "starting", "active", "suspended")),
            and_(lease.status == "offered", lease.created_at > now - timedelta(minutes=5))),
    ).limit(1)) is not None:
        return True
    run = HypermeshOnboardingRun
    if await session.scalar(select(run.id).where(
        run.tenant_id == tenant, run.device_id == device,
        run.state == "planned", run.reserves_host(), run.expires_at > now,
    ).limit(1)) is not None:
        return True
    validation = HypermeshModelValidation
    return await session.scalar(select(validation.id).where(
        validation.tenant_id == tenant, validation.lab_device_id == device,
        validation.state == "planned", validation.expires_at > now,
    ).limit(1)) is not None


def postponed(device):
    return (not device.enrolled or device.archived_at is not None or device.role != "host"
            or device.host_type != "model" or device.reboot_required or placement_blocked(device)
            or device.admin_selling_hold or device.leaser_selling_hold
            or device.sell_state not in {"selling", "n/a"}
            or device.loaded_instance_state != "none" or device.loaded_catalog_id
            or not device.observed_environment_hash)


def due_targets(tenant, network, device_id, now):
    target, plan = FleetTarget, FleetPlan
    return select(target, plan).join(
        plan, and_(target.tenant_id == plan.tenant_id, target.network == plan.network, target.plan_id == plan.id),
    ).where(
        target.tenant_id == tenant, target.network == network, target.device_id == device_id,
        plan.kind == "benchmark", or_(target.next_at <= now, target.state == "running"),
    ).order_by(
        (target.state == "running").desc(), target.next_at.asc().nulls_last(), plan.created_at, plan.id,
    ).limit(10).with_for_update(of=target)


async def finish_benchmark_lease(session, binding, now):
    lease_id = (binding or {}).get("benchmark_lease_id")
    if not lease_id:
        return
    lease = await session.scalar(select(HypermeshLease).where(
        HypermeshLease.id == UUID(str(lease_id)),
    ).with_for_update())
    if lease is not None and lease.status in ("paid", "starting", "active", "suspended"):
        lease.status = "ended"
        lease.ended_at = now


async def finish_previous(session, target, plan, now):
    previous = await session.scalar(select(HypermeshJob).where(
        HypermeshJob.tenant_id == target.tenant_id, HypermeshJob.id == target.job_id,
        HypermeshJob.device_id == target.device_id,
    ).with_for_update())
    if previous is not None and previous.status == "pending":
        if previous.until > now:
            return previous
        previous.status, previous.completed_at = "failed", now
        previous.dispatch_skip_reason, previous.result_effects_completed_at = FLEET_EXPIRED, now
    if previous is not None and previous.status in ("passed", "failed"):
        await finish_benchmark_lease(session, previous.lab_binding, now)
    target.state = "completed" if previous and previous.status == "passed" else "retryable"
    target.reason = previous.dispatch_skip_reason if previous else "assignment-missing"
    target.updated_at = now
    target.next_at = retry_time(plan, previous, now)
    return None


def skip(target, reason, now, *, delay=None):
    target.state, target.reason, target.updated_at = ("queued" if delay else "skipped"), reason, now
    target.next_at = now + delay if delay else None


async def ensure_benchmark_lease(session, device, plan, model, subject, now) -> HypermeshLease:
    intent = {"fleet_benchmark": {"plan_id": str(plan.id), "network": plan.network}}
    existing = await session.scalar(select(HypermeshLease).where(
        HypermeshLease.tenant_id == device.tenant_id,
        HypermeshLease.device_id == device.id,
        HypermeshLease.self_use.is_(True),
        HypermeshLease.status.in_(("paid", "starting", "active", "suspended")),
        HypermeshLease.creation_intent["fleet_benchmark"]["plan_id"].as_string() == str(plan.id),
    ).limit(1))
    if existing is not None:
        return existing
    renter = uuid_from_sub(subject) or uuid4()
    lease = HypermeshLease(
        id=uuid4(), tenant_id=device.tenant_id, kind="p2_loaded_model", status="active",
        renter_user_id=renter, class_id=device.class_id, catalog_id=model["model_id"],
        device_id=device.id, host_org_id=device.host_org_id, reserved_hours=1,
        created_at=now, activated_at=now, self_use=True, purpose="renter",
        creation_intent=intent,
    )
    session.add(lease)
    return lease


async def assign(session, device, target, plan, model, now):
    tenant, network = target.tenant_id, target.network
    action = plan.terms["action"]
    if device.required_certification_protocol and not model.get("approval"):
        skip(target, "requires-reviewed-benchmark", now)
        return None
    if device.host_org_id != target.owner_id or device.class_id not in model["classes"] or device.class_id not in SUPPORTED_CLASSES:
        skip(target, "host-scope-or-class-changed", now)
        return None
    if await model_blocked(session, tenant, network, device, model["model_id"]):
        interval = 300 if plan.terms.get("automatic_class") else action["interval_seconds"]
        skip(target, "model-blocked-by-leaser", now, delay=timedelta(seconds=interval) if interval else None)
        return None
    # Only the deployment-approved runtime repositories supply executable images.
    try:
        if model.get("approval"):
            Approval.model_validate(model["approval"])
        image = checked_image(model["runtime"], model["runtime_image"], model.get("approval"))
    except (HTTPException, ValueError):
        skip(target, "runtime-no-longer-authorized", now)
        return None
    entry = await session.scalar(select(HypermeshCatalogEntry).where(
        HypermeshCatalogEntry.tenant_id == tenant, HypermeshCatalogEntry.catalog_id == model["model_id"],
    ))
    if model.get("approval") and (entry is None or str(entry.benchmark_revision) != action["revision_id"]):
        skip(target, "model-revision-superseded", now)
        return None
    if entry is not None and entry.admission_id and entry.origin != "upload":
        skip(target, "catalog-quarantine", now)
        return None
    if postponed(device) or await already_occupied(session, tenant, device.id, now):
        skip(target, "host-paused-or-busy", now, delay=RECHECK)
        return None
    pending = await session.scalar(select(HypermeshJob.id).where(
        HypermeshJob.tenant_id == tenant, HypermeshJob.device_id == device.id,
        HypermeshJob.status == "pending",
    ).limit(1))
    if pending is not None:
        skip(target, "host-has-pending-work", now, delay=RECHECK)
        return None
    lease = await ensure_benchmark_lease(
        session, device, plan, model, plan.subject, now,
    )
    job = HypermeshJob(
        id=uuid4(), tenant_id=tenant, device_id=device.id, kind="compact_cert", status="pending",
        environment_hash=device.observed_environment_hash, created_at=now, until=now + CERT_JOB_PENDING_MAX_AGE,
        suite_id=action["bundle"], catalog_id=model["model_id"], file_hash=model["file_hash"],
        source_ref=model["source_ref"], size_bytes=model["size_bytes"], image_ref=image, runtime=model["runtime"],
        lab_binding={
            "automatic": bool(plan.terms.get("automatic_class")),
            "fleet_plan_id": str(plan.id), "network": network, "model_revision": action["revision_id"],
            "bundle": action["bundle"], "context_tokens": model["context_tokens"], "class_id": device.class_id,
            "hardware_shape_signature": device.hardware_shape_signature, "file_hash": model["file_hash"],
            "source_ref": model["source_ref"], "size_bytes": model["size_bytes"], "image_digest": image,
            "runtime": model["runtime"], "owner_id": str(device.host_org_id),
            "benchmark_lease_id": str(lease.id),
            "backend": BACKEND.get(model["runtime"], model["runtime"]),
            "approval": model.get("approval"), "artifact": model.get("artifact"),
        },
    )
    session.add(job)
    target.state, target.reason, target.job_id, target.updated_at = "running", None, job.id, now
    return job


def locked_device_query(tenant, device):
    return select(HypermeshDevice).where(
        HypermeshDevice.tenant_id == tenant, HypermeshDevice.id == device,
    ).with_for_update()


async def claim_next(device, *, now=None, capacity=None):
    """The host dequeue and the lease allocator share the device row lock."""
    if device.class_id not in SUPPORTED_CLASSES:
        return None
    now = now or datetime.now(UTC)
    tenant, network = device.tenant_id, configured_network()
    async with transaction(tenant) as session:
        due = select(FleetTarget.plan_id).where(
            FleetTarget.tenant_id == tenant, FleetTarget.network == network,
            FleetTarget.device_id == device.id,
            or_(FleetTarget.next_at <= now, FleetTarget.state == "running"),
        ).limit(1)
        if await session.scalar(due) is None and await session.scalar(
                active_plans(tenant, network, device.class_id).limit(1)) is None:
            return None
        locked = await session.scalar(locked_device_query(tenant, device.id))
        if locked is None:
            return None
        await reconcile(session, locked, network, now)
        for target, plan in (await session.execute(due_targets(tenant, network, device.id, now))).all():
            if target.state == "running":
                existing = await finish_previous(session, target, plan, now)
                if existing is not None:
                    return job_snapshot(existing)
                continue
            if plan.cancelled_at is not None:
                skip(target, "cancelled", now)
                continue
            from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX
            if locked.serial.startswith(SHARED_SERIAL_PREFIX) and (
                    capacity is None or (tenant, locked.id) not in capacity.devices):
                skip(target, "shared-capacity-unbound", now, delay=RECHECK)
                continue
            model = await session.scalar(select(FleetPlan).where(
                FleetPlan.tenant_id == tenant, FleetPlan.network == network, FleetPlan.kind == "model",
                FleetPlan.id == UUID(plan.terms["action"]["revision_id"]),
            ))
            if model is None:
                skip(target, "model-revision-missing", now)
                continue
            job = await assign(session, locked, target, plan, model.terms, now)
            if job is not None:
                return job_snapshot(job)
    return None


def job_snapshot(row):
    from hypermesh_service.domain.models import CertJob

    return CertJob.model_validate(row, from_attributes=True)


async def dispatchable(device, job, *, capacity=None):
    """Recheck current holds and blocks before redelivering an assignment."""
    if not fleet_job(job):
        return True
    now, network = datetime.now(UTC), configured_network()
    if job.until is None or job.until <= now or job.lab_binding["network"] != network:
        return False
    try:
        if job.lab_binding.get("approval"):
            Approval.model_validate(job.lab_binding["approval"])
        checked_image(job.runtime, job.image_ref, job.lab_binding.get("approval"))
    except (HTTPException, ValueError):
        return False
    async with transaction(device.tenant_id) as session:
        row = await session.scalar(locked_device_query(device.tenant_id, device.id))
        if row is None or postponed(row) or str(row.host_org_id) != job.lab_binding["owner_id"]:
            return False
        if row.class_id != job.lab_binding["class_id"] or row.observed_environment_hash != job.environment_hash:
            return False
        if job.lab_binding.get("automatic"):
            granted = await authority(session, row)
            if not granted or granted > job.created_at or row.hardware_shape_signature != job.lab_binding["hardware_shape_signature"]:
                return False
            if await session.scalar(active_plans(device.tenant_id, network, row.class_id).where(
                    FleetPlan.id == UUID(job.lab_binding["fleet_plan_id"]))) is None:
                return False
        if job.lab_binding.get("approval"):
            active = await session.scalar(select(HypermeshCatalogEntry.benchmark_revision).where(
                HypermeshCatalogEntry.tenant_id == device.tenant_id,
                HypermeshCatalogEntry.catalog_id == job.catalog_id,
            ))
            if str(active) != job.lab_binding["model_revision"]:
                return False
        if await model_blocked(session, device.tenant_id, network, row, job.catalog_id):
            return False
        from hypermesh_service.scoped_enrollment import SHARED_SERIAL_PREFIX
        if not row.serial.startswith(SHARED_SERIAL_PREFIX):
            return True
        # Claim only after the local benchmark lease committed. A repeated poll
        # reserves the same physical slot with the same idempotent lease ID.
        lease = await session.scalar(select(HypermeshLease).where(
            HypermeshLease.tenant_id == row.tenant_id, HypermeshLease.device_id == row.id,
            HypermeshLease.id == UUID(job.lab_binding["benchmark_lease_id"]),
            HypermeshLease.status == "active", HypermeshLease.self_use.is_(True),
            HypermeshLease.creation_intent["fleet_benchmark"]["plan_id"].as_string()
            == job.lab_binding["fleet_plan_id"],
        ).with_for_update())
        if lease is None or capacity is None or not capacity.covers(lease):
            return False
        try:
            await capacity.reserve(lease)
        except HTTPException as exc:
            if exc.status_code == 409:
                return False
            raise
        return True

async def record_result(store, device, job, *, passed, image_hash, environment_hash, now=None, unbenchable_reason=None):
    if job.status != "pending":
        return job
    now = now or datetime.now(UTC)
    measurement = job.certification_evidence or {}
    reason = None
    if (device.observed_environment_hash != job.environment_hash or environment_hash != job.environment_hash
            or device.class_id != job.lab_binding["class_id"]
            or device.hardware_shape_signature != job.lab_binding["hardware_shape_signature"]
            or str(device.host_org_id) != job.lab_binding["owner_id"]):
        reason = INPUTS_CHANGED
    elif job.until is None or job.until <= now:
        reason = FLEET_EXPIRED
    elif not passed:
        reason = "unbenchable:" + (unbenchable_reason or "model-run-failed")
    elif job.lab_binding.get("approval"):
        if image_hash != job.file_hash or not qualifies(job, measurement):
            reason = "unbenchable:scorecard-rejected"
    elif not image_hash or not measurement.get("decode_tok_s") or not measurement.get("sample_ms"):
        reason = "no-timed-benchmark-sample"
    from starlette.concurrency import run_in_threadpool

    _, current = await run_in_threadpool(store.claim_job_result, device.tenant_id, job.id, {
        "status": "failed" if reason else "passed", "completed_at": now,
        "result_effects_completed_at": now, "dispatch_skip_reason": reason,
        "image_hash": image_hash or None,
    })
    if current is None:
        raise HTTPException(404, "Benchmark assignment not found")
    return current
