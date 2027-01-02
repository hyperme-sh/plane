"""Reconcile opted-in network revisions while holding the polling device lock."""
from datetime import timedelta

from sqlalchemy import String, and_, cast, select

from hypermesh_service.models import (
    FleetPlan, FleetTarget, HypermeshCatalogEntry, HypermeshJob, HypermeshLabHostDesignation,
)


def active_plans(tenant, network, class_id):
    plan, catalog = FleetPlan, HypermeshCatalogEntry
    return select(plan).join(catalog, and_(
        catalog.tenant_id == tenant, catalog.class_id == class_id,
        cast(catalog.benchmark_revision, String) == plan.terms["action"]["revision_id"].as_string(),
    )).where(
        plan.tenant_id == tenant, plan.network == network, plan.kind == "benchmark",
        plan.owner_id.is_(None), plan.cancelled_at.is_(None),
        plan.terms["automatic_class"].as_string() == class_id,
    ).order_by(plan.id)


async def authority(session, device):
    receipt = HypermeshLabHostDesignation
    if not device.lab:
        return None
    latest = await session.scalar(select(receipt).where(
        receipt.tenant_id == device.tenant_id, receipt.device_id == device.id,
    ).order_by(receipt.sequence.desc()).limit(1))
    return latest.created_at if latest and latest.lab else None


def needs_refresh(job, device, granted):
    binding = job.lab_binding or {}
    return (job.environment_hash != device.observed_environment_hash
            or binding.get("hardware_shape_signature") != device.hardware_shape_signature
            or job.created_at < granted)


def refresh_due(target, job, device, granted):
    # A failed measurement backs off for its own inputs. Never shorten a
    # queued capacity, occupancy or model delay on the next poll.
    return (job is not None and needs_refresh(job, device, granted)
            and (target.next_at is None or (target.state == "retryable" and job.status == "failed")))


async def reconcile(session, device, network, now):
    if not device.host_org_id or not device.enrolled or device.archived_at is not None:
        return
    tenant = device.tenant_id
    plans = (await session.scalars(active_plans(tenant, network, device.class_id)
                                   .with_for_update(read=True, of=FleetPlan))).all()
    if not plans:
        return
    granted = await authority(session, device)
    targets = (await session.execute(select(FleetTarget, HypermeshJob).outerjoin(
        HypermeshJob, and_(HypermeshJob.tenant_id == tenant, HypermeshJob.device_id == device.id,
                           HypermeshJob.id == FleetTarget.job_id),
    ).where(FleetTarget.tenant_id == tenant, FleetTarget.network == network,
            FleetTarget.device_id == device.id, FleetTarget.plan_id.in_([p.id for p in plans]))
        .with_for_update(of=FleetTarget))).all()
    existing = {target.plan_id: (target, job) for target, job in targets}
    for plan in plans:
        target, job = existing.get(plan.id, (None, None))
        if target is None:
            target = FleetTarget(tenant_id=tenant, network=network, plan_id=plan.id,
                                 device_id=device.id, owner_id=device.host_org_id,
                                 state="queued", next_at=now, updated_at=now)
            session.add(target)
        if target.state == "running" or target.owner_id != device.host_org_id:
            continue
        if granted is None:
            target.state, target.reason, target.next_at = "skipped", "no-current-lab-authority", None
        elif target.reason == "no-current-lab-authority" or refresh_due(target, job, device, granted):
            target.state, target.reason, target.next_at = "queued", None, now
            target.updated_at = now
    await session.flush()


def retry_time(plan, previous, now):
    if plan.cancelled_at is not None:
        return None
    interval = plan.terms["action"]["interval_seconds"]
    if plan.terms.get("automatic_class") and previous and previous.status == "failed":
        interval = 3600
    return now + timedelta(seconds=interval) if interval else None
