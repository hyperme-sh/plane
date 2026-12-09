"""Mint a purpose=ir Ed25519 ticket that is not a renter checkout.

AIuditor classify uses this grant. It is not fyber.auditor.ticket/v0 (site
inbox). It is not POST /leases. Payments, lease_start, and payout stay off
this path. The host peer is allocated or reused; the ticket is the lease.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

from fastapi import HTTPException, Request, status

from controlplane_identity.internal_token import request_has_internal_token
from controlplane_identity.person_bind import uuid_from_sub
from controlplane_api.config import settings
from hypermesh_service.domain.models import (
    DEVICE_SECRET_HEAD,
    GATEWAY_SECRET_HEAD,
    SITE_TOKEN_HEAD,
    IssuedTicket,
    Lease,
    LeaseKind,
    LeaseStatus,
    PlaneRole,
    TicketPurpose,
    looks_like_site_machine_token,
)
from hypermesh_service.lease_auth import _exchange_jwt_claims, _tenant_session_claims
from hypermesh_service.leases import _issue_active_ticket, record_lease_audit
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.store import HypermeshStore
from hypermesh_service.tenant import require_tenant_id
from hypermesh_ticket import TICKET_PURPOSE_IR, normalize_ticket_purpose
from hypermesh_service.tunnels import allocate_tunnel

AUDITOR_TICKET_AUTH_REQUIRED = (
    "tenant-session JWT, purpose=ir or purpose=service exchange, or internal token required"
)
AUDITOR_TICKET_RENTER_KEY = "renter API key cannot mint an auditor ticket"
DEVICE_NOT_FOUND = "Device not found"
DEVICE_NOT_ENROLLED = "device is not enrolled"
DEVICE_ROLE_NOT_HOST = "device role is not host"
RENTER_LEASE_ON_DEVICE = "device has a renter lease"
AUDITOR_TICKET_EXISTS = "device already has an auditor ticket"
GATEWAY_REQUIRED = "gateway required to issue ticket"
TICKET_ISSUE_FAILED = "could not issue ticket"

_MACHINE_HEADS = (DEVICE_SECRET_HEAD, GATEWAY_SECRET_HEAD, SITE_TOKEN_HEAD, "hm1.")
_AUDITOR_EXCHANGE_PURPOSES = frozenset({"ir", "service"})
_RESERVED_HOURS_MAX = 24 * 30
_INTERNAL_ACTOR = uuid.UUID(int=0)


def require_auditor_ticket_actor(request: Request) -> uuid.UUID:
    """Bound JWT / IR or service exchange / internal. Never a renter key."""

    tenant_id = require_tenant_id(request)
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return tenant_id
    secret = bearer_secret(request)
    if secret is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=AUDITOR_TICKET_AUTH_REQUIRED,
        )
    if secret.startswith(_MACHINE_HEADS) or looks_like_site_machine_token(secret):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=AUDITOR_TICKET_AUTH_REQUIRED,
        )
    if _tenant_session_claims(secret) is not None:
        return tenant_id
    exchange = _exchange_jwt_claims(secret)
    if exchange is not None:
        purpose = str(exchange.get("purpose") or "").strip().lower()
        if purpose not in _AUDITOR_EXCHANGE_PURPOSES:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=AUDITOR_TICKET_RENTER_KEY,
            )
        return tenant_id
    raise HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=AUDITOR_TICKET_AUTH_REQUIRED,
    )


def operator_user_id(request: Request) -> uuid.UUID:
    secret = bearer_secret(request)
    if secret is None:
        return _INTERNAL_ACTOR
    for claims in (_tenant_session_claims(secret), _exchange_jwt_claims(secret)):
        if claims is None:
            continue
        bound = uuid_from_sub(str(claims.get("sub") or ""))
        if bound is not None:
            return bound
    return _INTERNAL_ACTOR


def issue_auditor_ticket(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    device_id: uuid.UUID,
    *,
    reserved_hours: int,
    operator_user_id: uuid.UUID,
    now: datetime | None = None,
) -> IssuedTicket:
    """Create an ACTIVE purpose=ir lease and sign the ticket. No payment dispatch."""

    device = store.devices_for(tenant_id).get(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail=DEVICE_NOT_FOUND)
    if not device.enrolled:
        raise HTTPException(status_code=409, detail=DEVICE_NOT_ENROLLED)
    if device.role != PlaneRole.HOST:
        raise HTTPException(status_code=409, detail=DEVICE_ROLE_NOT_HOST)
    live = store.active_lease_on_device(tenant_id, device_id)
    if live is not None:
        if normalize_ticket_purpose(live.purpose) != TICKET_PURPOSE_IR:
            raise HTTPException(status_code=409, detail=RENTER_LEASE_ON_DEVICE)
        raise HTTPException(status_code=409, detail=AUDITOR_TICKET_EXISTS)
    if store.primary_gateway(tenant_id) is None:
        raise HTTPException(status_code=503, detail=GATEWAY_REQUIRED)

    clock = now if now is not None else datetime.now(UTC)
    if clock.tzinfo is None:
        clock = clock.replace(tzinfo=UTC)
    hours = max(1, min(int(reserved_hours), _RESERVED_HOURS_MAX))
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind=LeaseKind.P1_HARDWARE,
        status=LeaseStatus.ACTIVE,
        renter_user_id=operator_user_id,
        class_id=device.class_id,
        catalog_id=None,
        device_id=device.id,
        host_org_id=device.host_org_id,
        reserved_hours=hours,
        created_at=clock,
        activated_at=clock,
        purpose=TicketPurpose.IR,
        contract_id=uuid.uuid4(),
        # IR authority is issued by the authenticated operator, not checkout.
        contract_until=clock + timedelta(hours=hours),
    )
    store.leases_for(tenant_id)[lease.id] = lease
    record_lease_audit(store, lease, reason="auditor_ticket", now=clock)
    tunnel = allocate_tunnel(
        store,
        tenant_id=tenant_id,
        lease_id=lease.id,
        device_id=device.id,
    )
    issued = _issue_active_ticket(store, lease, tunnel, now=clock)
    if issued is None:
        raise HTTPException(status_code=503, detail=TICKET_ISSUE_FAILED)
    return issued
