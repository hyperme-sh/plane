"""Who may create, re-key, and retire a host organization's devices.

Host support operators (operator:support, the permission the operator
console's Hosts plugin requires), purpose=service
exchange JWTs and the internal token act on the whole tenant. Any other tenant
session acts only for the host organization bound to its subject. That binding
is the durable one host registration uses, rechecked on every call. Machine
credentials never reach these doors.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from fastapi import HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from api.domain.operator.claims import permissions_from_claims
from controlplane_api.config import settings
from controlplane_api.permissions import Permission
from controlplane_identity.internal_token import request_has_internal_token
from hypermesh_service.lease_auth import (
    _claimed_tenant,
    _exchange_jwt_claims,
    _looks_like_forbidden_machine,
    _tenant_session_claims,
)
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id

# operator:console only opens the console; host writes need host support.
HOST_ADMIN_PERMISSION = Permission.OPERATOR_SUPPORT.value
SESSION_REQUIRED = "tenant-session JWT or internal token required"
NOT_OWNER = "Only the host's organization or host support can change this host"


@dataclass(frozen=True, slots=True)
class DeviceWriter:
    """fleet_wide callers act on any device; others only on host_org_id."""

    fleet_wide: bool
    host_org_id: uuid.UUID | None = None
    # A signed-in person, as opposed to service or internal automation.
    human: bool = False
    audit_actor: str = "system:internal-token"

    def require(self, host_org_id: uuid.UUID) -> None:
        if not self.fleet_wide and host_org_id != self.host_org_id:
            raise HTTPException(status_code=403, detail=NOT_OWNER)


async def session_host_org(tenant_id: uuid.UUID, claims: dict) -> uuid.UUID:
    """The subject's host organization, with active membership and no ban.

    Raises 403 when the subject holds no host grant in this tenant.
    """

    from controlplane_tenancy.db_session import get_session_maker
    from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
    from hypermesh_service.host_registration import owner

    try:
        async with get_session_maker()() as session:
            await set_current_tenant_id_guc(session, tenant_id)
            return await owner(session, tenant_id, claims)
    except SQLAlchemyError:
        raise HTTPException(
            status_code=503, detail="Host ownership could not be checked; retry"
        ) from None


async def require_device_writer(request: Request) -> tuple[uuid.UUID, DeviceWriter]:
    tenant_id = require_tenant_id(request)
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return tenant_id, DeviceWriter(fleet_wide=True)
    secret = bearer_secret(request)
    if secret is None or _looks_like_forbidden_machine(secret):
        raise HTTPException(status_code=401, detail=SESSION_REQUIRED)
    exchange = _exchange_jwt_claims(secret)
    if exchange is not None:
        purpose = str(exchange.get("purpose") or "").strip().lower()
        if purpose != "service" or _claimed_tenant(exchange) != str(tenant_id):
            raise HTTPException(status_code=403, detail=NOT_OWNER)
        subject = str(exchange.get("sub") or "").strip()
        actor = f"service:{subject}" if subject else "system:service-exchange"
        return tenant_id, DeviceWriter(fleet_wide=True, audit_actor=actor)
    session = _tenant_session_claims(secret)
    if session is None or not str(session.get("sub") or "").strip():
        raise HTTPException(status_code=401, detail=SESSION_REQUIRED)
    if _claimed_tenant(session) != str(tenant_id):
        raise HTTPException(status_code=403, detail="X-Tenant-ID must match token tenant")
    actor = f"session:{session['sub']}"
    if HOST_ADMIN_PERMISSION in permissions_from_claims(session):
        return tenant_id, DeviceWriter(fleet_wide=True, human=True, audit_actor=actor)
    org = await session_host_org(tenant_id, session)
    return tenant_id, DeviceWriter(fleet_wide=False, host_org_id=org, human=True, audit_actor=actor)


async def require_device_owner(request: Request, store, device_id: uuid.UUID):
    """Authorize a write to one existing device.

    Returns (tenant_id, writer, device). Unknown device: 404. Another host
    organization's device: 403.
    """

    tenant_id, writer = await require_device_writer(request)
    device = store.devices_for(tenant_id).get(device_id)
    if device is None:
        raise HTTPException(status_code=404, detail="Device not found")
    writer.require(device.host_org_id)
    return tenant_id, writer, device


async def caller_host_org(
    request: Request, tenant_id: uuid.UUID, writer: DeviceWriter
) -> uuid.UUID | None:
    """The caller's own host organization, never another host's.

    Organization sessions already carry it. Host support sessions use their
    own host membership when they hold one. Service and internal callers, and
    support without a membership, have none.
    """

    if writer.host_org_id is not None:
        return writer.host_org_id
    if request_has_internal_token(request, settings.hypermesh_internal_token):
        return None
    secret = bearer_secret(request)
    if secret is None or _exchange_jwt_claims(secret) is not None:
        return None
    claims = _tenant_session_claims(secret)
    if claims is None:
        return None
    try:
        return await session_host_org(tenant_id, claims)
    except HTTPException as exc:
        if exc.status_code == 403:
            return None
        raise
