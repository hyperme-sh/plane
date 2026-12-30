"""Tenant-scoped operational health for the configured network."""

import asyncio
import logging
from datetime import UTC, datetime, timedelta

from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import and_, func, select
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.fleet_health import DEFAULT_HEARTBEAT_STALE_S
from hypermesh_service.lab_hosts import configured_network, network_admin
from hypermesh_service.lease_operator_authority import require_current_network_operator
from hypermesh_service.models import (
    HypermeshDevice as Device,
    HypermeshDeviceHealth as Health,
    HypermeshFleetHealthConfig as Config,
    HypermeshGateway as Gateway,
    HypermeshGatewayMetric as Metric,
    HypermeshLease as Lease,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/hypermesh/networks", tags=["network-health"])


async def hosts(session, tenant, now, *, public_only=False):
    window = await session.scalar(
        select(Config.heartbeat_stale_s).where(Config.tenant_id == tenant)
    )
    window = window if window is not None else DEFAULT_HEARTBEAT_STALE_S
    cutoff = now - timedelta(seconds=window)
    heartbeat = Device.last_heartbeat_at
    fresh = heartbeat.between(cutoff, now)
    failed_sync = and_(
        Health.received_at.between(cutoff, now), Health.last_sync_error_class.is_not(None)
    ).is_(True)
    active = and_(fresh, ~failed_sync)
    model = Device.host_type == "model"
    roster = [Device.tenant_id == tenant, Device.role == "host",
              Device.enrolled.is_(True), Device.archived_at.is_(None)]
    if public_only:
        from hypermesh_service.recertification import certified_seller_filter

        roster.extend((
            certified_seller_filter(Device, now),
            Device.lab.is_(False),
            Device.leaser_selling_hold.is_(False),
            Device.admin_selling_hold.is_(False),
            Device.private_host.is_(False),
            Device.owner_close_requested_at.is_(None),
            Device.reboot_required.is_(False),
        ))
    row = (await session.execute(
        select(
            func.count().label("total"),
            func.count().filter(active).label("active"),
            func.count().filter(fresh, failed_sync).label("unreachable"),
            func.count().filter(heartbeat < cutoff).label("stale"),
            func.count().filter(heartbeat.is_(None) | (heartbeat > now)).label("unknown"),
            func.count().filter(model).label("model_hosts"),
            func.count().filter(model, active).label("active_model_hosts"),
            func.max(heartbeat).filter(heartbeat <= now).label("last_observed_at"),
        ).select_from(Device).outerjoin(Health, and_(
            Health.tenant_id == Device.tenant_id, Health.device_id == Device.id,
        )).where(*roster)
    )).mappings().one()
    return dict(row) | {"stale_after_s": window}


async def gateways(session, tenant, now):
    # An absence of metrics establishes neither availability nor an outage.
    cutoff = now - timedelta(seconds=DEFAULT_HEARTBEAT_STALE_S)
    observed = (
        select(Metric.gateway_id, func.max(Metric.recorded_at).label("seen"))
        .where(Metric.tenant_id == tenant, Metric.recorded_at <= now)
        .group_by(Metric.gateway_id).subquery()
    )
    seen = observed.c.seen
    row = (await session.execute(
        select(
            func.count().label("total"),
            func.count().filter(seen >= cutoff).label("reachable"),
            func.count().filter(seen < cutoff).label("stale"),
            func.count().filter(seen.is_(None)).label("unknown"),
            func.max(seen).label("last_observed_at"),
        ).select_from(Gateway).outerjoin(observed, observed.c.gateway_id == Gateway.id)
        .where(Gateway.tenant_id == tenant)
    )).mappings().one()
    return dict(row) | {"stale_after_s": DEFAULT_HEARTBEAT_STALE_S}


async def leases(session, tenant, now):
    result = await session.execute(
        select(Lease.status, func.count()).where(
            Lease.tenant_id == tenant, Lease.status.in_(("active", "starting", "suspended")),
        ).group_by(Lease.status)
    )
    return {"active": 0, "starting": 0, "suspended": 0} | dict(result.all())


async def read_source(maker, reader, tenant, now):
    try:
        async with asyncio.timeout(3), maker() as session:
            async with session.begin():
                await set_current_tenant_id_guc(session, tenant)
                data = await reader(session, tenant, now)
        return {"status": "available", "read_at": datetime.now(UTC), "data": data}
    except (SQLAlchemyError, TimeoutError):
        logger.warning("Network health source unavailable: %s", reader.__name__)
        return {"status": "unavailable", "read_at": None, "data": None}


@router.get("/{network}/health")
async def network_health(request: Request, response: Response, network: str):
    """Summarize observed health and model-host capacity for this tenant.

    A fresh host sync failure counts as unreachable. Gateway reachability is
    inferred from recent metrics. Capacity counts are roster counts.
    """
    response.headers["Cache-Control"] = "no-store"
    if network != configured_network():
        raise HTTPException(403, "Network scope differs")
    tenant, subject = await asyncio.to_thread(network_admin, request)
    await require_current_network_operator(request, tenant, subject, network=network)
    try:
        maker = get_session_maker()
    except RuntimeError:
        raise HTTPException(503, "Network health storage is not configured") from None
    now = datetime.now(UTC)
    sources = {}
    for reader in (hosts, gateways, leases):
        sources[reader.__name__] = await read_source(maker, reader, tenant, now)
    return {"network": network, "tenant_id": tenant, "as_of": now, "sources": sources}
