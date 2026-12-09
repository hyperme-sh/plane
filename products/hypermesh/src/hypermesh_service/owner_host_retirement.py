"""Finish verified owner closure after contracted host workloads end."""

import logging

from sqlalchemy import func, select, update

from hypermesh_service.deenroll import deenroll_device
from hypermesh_service.models import (
    HypermeshDevice,
    HypermeshJob,
    HypermeshLease,
    HypermeshModelValidation,
)
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.private_models.database import transaction

logger = logging.getLogger(__name__)
BATCH_SIZE = 50


def retirement_candidates(tenant):
    device = HypermeshDevice
    lease = HypermeshLease
    unfinished_contract = select(lease.id).where(
        lease.tenant_id == device.tenant_id,
        lease.device_id == device.id,
        lease.status.in_(("paid", "starting", "active", "suspended")),
    ).exists()
    unfinished_stop = select(HypermeshJob.id).where(
        HypermeshJob.tenant_id == device.tenant_id,
        HypermeshJob.device_id == device.id,
        HypermeshJob.kind == "lease_stop",
        HypermeshJob.status == "pending",
    ).exists()
    lab = HypermeshModelValidation
    reserved_lab = select(lab.id).where(
        lab.tenant_id == device.tenant_id,
        lab.lab_device_id == device.id,
        lab.state == "planned",
        lab.expires_at > func.now(),
    ).exists()
    return select(device.id, device.owner_close_requested_at).where(
        device.tenant_id == tenant,
        device.owner_close_requested_at.is_not(None),
        ~unfinished_contract,
        ~unfinished_stop,
        ~reserved_lab,
    ).order_by(device.owner_close_requested_at, device.id).limit(BATCH_SIZE)


async def retire_drained_hosts(store, tenant):
    if not isinstance(store._persist, SqlPersistSession):
        return
    lock = "owner-host-retirement"
    if not store.try_tenant_job_lock(tenant, lock):
        return
    try:
        async with transaction(tenant) as session:
            ready = (await session.execute(retirement_candidates(tenant))).all()
        for device_id, requested_at in ready:
            try:
                store.reload_host_eligibility(tenant, tables=("leases",))
                await deenroll_device(
                    store, tenant, device_id, drained_owner_close=True,
                    actor="system:owner-host-retirement", reason="owner_closed",
                )
                async with transaction(tenant) as session:
                    await session.execute(update(HypermeshDevice).where(
                        HypermeshDevice.tenant_id == tenant,
                        HypermeshDevice.id == device_id,
                        HypermeshDevice.owner_close_requested_at == requested_at,
                        HypermeshDevice.enrolled.is_(False),
                    ).values(owner_close_requested_at=None))
            except Exception:
                logger.exception("Owner closure retirement remains pending for host %s", device_id)
    finally:
        store.release_tenant_job_lock(tenant, lock)
