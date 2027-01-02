"""Read current tenant and approval facts for a verified tenant session."""

import asyncio
from typing import Literal
from uuid import UUID

from controlplane_identity.security.tenant_session_jwt import (
    is_smoke_session,
    try_decode_tenant_session_jwt,
)
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel

from hypermesh_service.identity_authority import current_tenant_activity, current_tenant_membership
from hypermesh_service.lease_operator_authority import can_resolve_approval
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import _tenant_from_bound_jwt, require_tenant_id


router = APIRouter(prefix="/hypermesh/aiuditor", tags=["aiuditor-tenancy"])


class TenantAuthority(BaseModel):
    version: Literal[1] = 1
    tenant_id: UUID
    subject: str
    tenant_active: bool
    member_active: bool
    approval_allowed: bool


@router.get("/tenant-authority", response_model=TenantAuthority)
async def tenant_authority(request: Request, response: Response) -> TenantAuthority:
    token = bearer_secret(request)
    claims = try_decode_tenant_session_jwt(token) if token else None
    if not claims:
        raise HTTPException(401, "Verified tenant session required")

    subject = claims.get("sub")
    if (
        claims.get("azp") != "controlplane-frontend"
        or is_smoke_session(claims)
        or not isinstance(subject, str)
        or not subject.strip()
        or len(subject) > 512
    ):
        raise HTTPException(403, "Named frontend tenant session required")
    tenant = require_tenant_id(request)
    if str(tenant) != claims.get("tenant_id"):
        raise HTTPException(403, "Session tenant mismatch")

    tenant_active, member_active = await current_tenant_membership(tenant, subject)
    allowed = member_active and await can_resolve_approval(request, tenant, subject)
    response.headers["Cache-Control"] = "no-store"
    return TenantAuthority(
        tenant_id=tenant,
        subject=subject,
        tenant_active=tenant_active,
        member_active=member_active,
        approval_allowed=allowed,
    )


class TenantStatus(BaseModel):
    version: Literal[1] = 1
    request_id: UUID
    tenant_id: UUID
    tenant_active: bool


@router.get("/tenant-status", response_model=TenantStatus)
async def tenant_status(request: Request, response: Response, request_id: UUID) -> TenantStatus:
    """Read only the JWT's own partition status, including for exchange tokens."""
    token = bearer_secret(request)
    tenant = await asyncio.to_thread(_tenant_from_bound_jwt, token) if token else None
    if tenant is None:
        raise HTTPException(401, "Bound tenant credential required")
    if request.headers.getlist("x-tenant-id") != [str(tenant)]:
        raise HTTPException(403, "Tenant mismatch")
    response.headers["Cache-Control"] = "no-store"
    return TenantStatus(
        request_id=request_id, tenant_id=tenant, tenant_active=await current_tenant_activity(tenant)
    )


@router.get("/internal/tenant-status", response_model=TenantStatus)
async def internal_tenant_status(request: Request, response: Response, request_id: UUID) -> TenantStatus:
    """Purpose-authenticated calls have no end-user JWT to forward."""
    from controlplane_api.config import settings
    from controlplane_identity.internal_token import request_has_internal_token

    if (request.headers.getlist("authorization")
            or len(request.headers.getlist("x-internal-token")) != 1
            or not request_has_internal_token(request, settings.hypermesh_internal_token)):
        raise HTTPException(401, "Authenticated Plane service required")
    tenant = require_tenant_id(request)
    if request.headers.getlist("x-tenant-id") != [str(tenant)]:
        raise HTTPException(403, "Tenant mismatch")
    response.headers["Cache-Control"] = "no-store"
    return TenantStatus(
        request_id=request_id, tenant_id=tenant, tenant_active=await current_tenant_activity(tenant)
    )
