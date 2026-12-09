"""Bounded health projection for a renter or the lease's host organization."""

import uuid
from datetime import UTC, datetime, timedelta

from controlplane_api.config import settings
from controlplane_identity.internal_token import request_has_internal_token
from controlplane_tenancy.db_session import get_db_session
from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import select

from hypermesh_service.device_access import caller_host_org, require_device_writer
from hypermesh_service.fleet_health import DEFAULT_HEARTBEAT_STALE_S
from hypermesh_service.internal_auth import lease_reader_id
from hypermesh_service.lab_hosts import configured_network
from hypermesh_service.lease_auth import refuse_machine_renter_identity, require_lease_create_principal
from hypermesh_service.models import (
    HypermeshDevice as Device,
    HypermeshFleetHealthConfig as Config,
    HypermeshGatewayMetric as Metric,
    HypermeshLease as Lease,
    HypermeshRevokedTicket as RevokedTicket,
    HypermeshTicket as Ticket,
)
from hypermesh_service.tenant import require_tenant_id

router = APIRouter(prefix="/hypermesh/networks", tags=["lease-health"])


async def may_read(request, tenant, lease):
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return False
    try:
        reader = await lease_reader_id(request, tenant)
        if reader is None:
            # An unbound renter exchange has existing tenant-wide read scope.
            return require_lease_create_principal(request, tenant).kind == "renter"
    except HTTPException as exc:
        if exc.status_code not in (401, 403):
            raise
    else:
        if reader == lease.renter_user_id:
            return True

    if lease.host_org_id is None:
        return False
    try:
        _, writer = await require_device_writer(request)
        return await caller_host_org(request, tenant, writer) == lease.host_org_id
    except HTTPException as exc:
        if exc.status_code not in (401, 403):
            raise
        return False


def observation(observed, now, window):
    if observed is None or observed > now:
        return {"status": "unknown", "observed_at": None}
    status = "stale" if observed < now - timedelta(seconds=window) else "observed"
    return {"status": status, "observed_at": observed}


@router.get("/{network}/leases/{lease_id}/health")
async def lease_health(request: Request, response: Response, network: str, lease_id: uuid.UUID):
    """Report current observations only for systems bound to this active lease."""
    if network != configured_network():
        raise HTTPException(403, "Network scope differs")
    refuse_machine_renter_identity(request)
    tenant = require_tenant_id(request)
    try:
        session = get_db_session()
    except RuntimeError:
        raise HTTPException(503, "Lease health storage is not configured") from None
    lease = await session.scalar(select(Lease).where(Lease.id == lease_id, Lease.tenant_id == tenant))
    if lease is None or not await may_read(request, tenant, lease):
        raise HTTPException(404, "Lease not found")

    now = datetime.now(UTC)
    if (
        lease.status != "active" or lease.activated_at is None
        or lease.activated_at > now or lease.ended_at is not None
        or lease.close_requested_at is not None
        or (lease.contract_until is not None and lease.contract_until <= now)
    ):
        raise HTTPException(404, "Lease not found")

    ticket_expiry = await session.scalar(select(Ticket.exp).where(
        Ticket.tenant_id == tenant, Ticket.lease_id == lease_id,
    ))
    revoked = await session.scalar(select(RevokedTicket.lease_id).where(
        RevokedTicket.tenant_id == tenant, RevokedTicket.lease_id == lease_id,
    ))
    expires_at = ticket_expiry or lease.activated_at + timedelta(hours=lease.reserved_hours)
    if revoked is not None or expires_at <= now:
        raise HTTPException(404, "Lease not found")

    window = await session.scalar(select(Config.heartbeat_stale_s).where(Config.tenant_id == tenant))
    heartbeat = await session.scalar(select(Device.last_heartbeat_at).where(
        Device.tenant_id == tenant, Device.id == lease.device_id, Device.role == "host",
        Device.host_org_id == lease.host_org_id, Device.enrolled.is_(True), Device.archived_at.is_(None),
        Device.last_heartbeat_at >= lease.activated_at,
    ))
    metric = (await session.execute(
        select(Metric.recorded_at, Metric.bytes_in, Metric.bytes_out, Metric.handshake_count)
        .join(Ticket, (Ticket.tenant_id == Metric.tenant_id)
              & (Ticket.lease_id == Metric.lease_id)
              & (Ticket.assigned_gateway_id == Metric.gateway_id))
        .where(Metric.tenant_id == tenant, Metric.lease_id == lease_id,
               Ticket.device_id == lease.device_id,
               Metric.recorded_at.between(lease.activated_at, now))
        .order_by(Metric.recorded_at.desc(), Metric.id.desc()).limit(1)
    )).one_or_none()
    gateway = observation(metric.recorded_at if metric else None, now, DEFAULT_HEARTBEAT_STALE_S)
    gateway["counters"] = None
    if metric is not None and gateway["status"] == "observed":
        gateway["counters"] = {
            "bytes_in": metric.bytes_in, "bytes_out": metric.bytes_out,
            "handshake_count": metric.handshake_count,
        }
    response.headers["Cache-Control"] = "no-store"
    return {
        "network": network, "lease_id": lease_id, "lease_status": lease.status,
        "as_of": now,
        "host": observation(heartbeat, now, window or DEFAULT_HEARTBEAT_STALE_S),
        "gateway": gateway,
    }
