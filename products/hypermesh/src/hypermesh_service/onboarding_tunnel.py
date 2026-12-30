"""Allocate an idle host peer for an explicit inactive onboarding probe."""
from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime
from ipaddress import IPv4Network

from fastapi import HTTPException, Request, Response
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError

from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.domain.models import placement_blocked
from hypermesh_service.models import HypermeshDevice, HypermeshGateway, HypermeshTunnel
from hypermesh_service.host_onboarding import (
    OnboardingCheck, authenticated_snapshot, check_onboarding, router,
)
from hypermesh_service.persist import tunnel_lock_keys
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID, configured_primary_gateway_id
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id
from hypermesh_service.tunnels import next_overlay_address, production_wireguard_route, require_peer_overlay, wg_endpoint, wg_overlay

PRODUCTION_IDLE_PEERS_PER_ORG = 8
PRODUCTION_IDLE_PEERS_PER_TENANT = 32


async def require_production_onboarding_capacity(session, device, gateway_id, rows):
    """Bound new idle peers under the tenant's existing allocation lock."""
    idle = [row for row in rows if row.assigned_gateway_id == gateway_id
            and row.status == "allocated" and row.lease_id is None]
    if len(idle) >= PRODUCTION_IDLE_PEERS_PER_TENANT:
        raise HTTPException(409, "Production WireGuard onboarding capacity reached")
    count = await session.scalar(select(func.count()).select_from(HypermeshDevice).where(
        HypermeshDevice.tenant_id == device.tenant_id,
        HypermeshDevice.host_org_id == device.host_org_id,
        HypermeshDevice.id.in_({row.device_id for row in idle}),
    ))
    if count >= PRODUCTION_IDLE_PEERS_PER_ORG:
        raise HTTPException(409, "Organization WireGuard onboarding capacity reached")


def idle_peer(device, gateway, rows):
    """Reuse identity/address; fail closed on conflicting legacy gateway keys."""
    active = [row for row in rows if row.status == "allocated"]
    owned = [row for row in active if row.device_id == device.id]
    if len(owned) > 1:
        raise HTTPException(409, "Multiple host peers; operator reconciliation required")
    gateway_peers = [row for row in active if row.assigned_gateway_id == gateway.id]
    keys = {row.server_public_key for row in gateway_peers}
    public = gateway.wg_public_key
    if not public or any(key != public for key in keys):
        raise HTTPException(409, "Gateway WireGuard public key is not registered or conflicts with peers")
    try:
        production_route = production_wireguard_route(device.tenant_id)
    except ValueError as error:
        raise HTTPException(503, str(error)) from None
    endpoint, overlay = production_route or (wg_endpoint(), wg_overlay())
    if owned:
        row = owned[0]
        if (row.assigned_gateway_id != gateway.id or row.lease_id is not None
                or row.peer_public_key != device.wg_public_key
                or row.expires_at is not None):
            raise HTTPException(409, "Existing host peer cannot be used for inactive onboarding")
        try:
            require_peer_overlay(row, overlay)
            if production_route and row.endpoint != endpoint:
                raise ValueError("Existing Host tunnel belongs to a different WireGuard endpoint")
        except ValueError as error:
            raise HTTPException(409, str(error)) from None
        return row, False
    try:
        address = next_overlay_address(overlay, (row.client_address for row in active))
    except ValueError as error:
        raise HTTPException(409, str(error)) from None
    return HypermeshTunnel(
        id=uuid.uuid4(), tenant_id=device.tenant_id, device_id=device.id,
        assigned_gateway_id=gateway.id, lease_id=None, status="allocated",
        endpoint=endpoint, server_public_key=public,
        peer_private_key=None, peer_public_key=device.wg_public_key,
        allowed_ips=str(overlay), client_address=address, ack_applied=False,
        created_at=datetime.now(UTC), expires_at=None,
    ), True


@router.post("/tunnel")
async def prepare_onboarding_tunnel(request: Request, body: OnboardingCheck, response: Response):
    checked = await check_onboarding(request, body, response)
    if checked["aiuditor_program_state"] != "ready":
        raise HTTPException(409, "Resolve the AIuditor program gate before WireGuard onboarding")
    tenant_id = require_tenant_id(request)
    from hypermesh_service.machine_identity import token_digest
    digest = token_digest(bearer_secret(request))
    try:
        async with get_session_maker()() as session:
            try:
                await set_current_tenant_id_guc(session, tenant_id)
                a, b = tunnel_lock_keys(tenant_id)
                acquired = (await session.execute(text(
                    "SELECT pg_try_advisory_xact_lock(:a, :b)"
                ), {"a": a, "b": b})).scalar_one()
                if not acquired:
                    raise HTTPException(409, "WireGuard allocation busy; retry with the same identity")
                # Includes the tenant row: serialize onboarding allocations across
                # replicas, and recheck retirement/holds after the service probe.
                device, current = await authenticated_snapshot(
                    session, tenant_id, digest, body, lock=True)
                recovery = device.sell_state in ("draining", "selling") and device.path_b_state == "green"
                if (not current["class_available"] or current["class_id"] != checked["class_id"]
                        or current["path_a_state"] not in ("pending", "accepted")
                        or (not recovery and device.sell_state not in ("paused", "n/a", "selling"))
                        or device.path_b_state not in ("uncertified", "green")
                        or device.loaded_instance_state != "none" or device.loaded_catalog_id
                        or device.lab or placement_blocked(device)):
                    raise HTTPException(409, "Host must be idle, eligible for onboarding or recovery, and free of holds")
                gateway_query = select(HypermeshGateway).where(
                    HypermeshGateway.tenant_id == tenant_id, HypermeshGateway.role == "gateway",
                )
                gateway_id = configured_primary_gateway_id() if tenant_id == MARKETPLACE_TENANT_ID else None
                if gateway_id is not None:
                    gateway_query = gateway_query.where(HypermeshGateway.id == gateway_id)
                gateways = list((await session.scalars(
                    gateway_query.order_by(HypermeshGateway.created_at, HypermeshGateway.id)
                )).all())
                if len(gateways) != 1:
                    raise HTTPException(409, "Configure exactly one onboarding gateway for this tenant")
                rows = list((await session.scalars(select(HypermeshTunnel).where(
                    HypermeshTunnel.tenant_id == tenant_id,
                ))).all())
                if recovery and not any(row.status == "allocated" and row.device_id == device.id for row in rows):
                    raise HTTPException(409, "Recovery requires the existing idle host peer")
                peer, created = idle_peer(device, gateways[0], rows)
                if created:
                    if gateway_id is not None:
                        await require_production_onboarding_capacity(session, device, gateway_id, rows)
                    session.add(peer)
                # No private keys, lease, ack, certification, liveness or selling mutation.
                result = {**current, "aiuditor_program_state": "ready",
                        "tunnel": {"tunnel_id": str(peer.id), "status": peer.status,
                                   "lease_id": None, "endpoint": peer.endpoint,
                                   "server_public_key": peer.server_public_key,
                                   "peer_public_key": peer.peer_public_key,
                                   "client_address": peer.client_address,
                                   "probe_address": str(IPv4Network(peer.allowed_ips).network_address + 1)}}
                await session.commit()
                return result
            except Exception:
                await session.rollback()
                raise
    except SQLAlchemyError:
        raise HTTPException(503, "WireGuard allocation unavailable; retry with the same identity") from None
