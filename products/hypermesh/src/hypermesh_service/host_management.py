"""Owner-resolved host management scope for browser-initiated commands."""

import uuid

from fastapi import APIRouter, Request, Response
from pydantic import BaseModel

from hypermesh_service.host_registration import BROWSER_CLIENT, transaction

router = APIRouter(prefix="/hypermesh/host-management", tags=["host-management"])


class HostManagementContext(BaseModel):
    tenant_id: uuid.UUID
    host_org_id: uuid.UUID
    subject: str


@router.get("/context", response_model=HostManagementContext)
async def context(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with transaction(request, (BROWSER_CLIENT,)) as (
        _,
        tenant_id,
        subject,
        org_id,
    ):
        return HostManagementContext(
            tenant_id=tenant_id, host_org_id=org_id, subject=subject
        )


class OwnershipRead(BaseModel):
    model_config = {"extra": "forbid"}
    host_org_id: uuid.UUID
    subject: str


@router.post("/ownership", include_in_schema=False)
async def ownership(request: Request, body: OwnershipRead, response: Response):
    """Current subject-bound authority, for payment's stored enrollment only."""
    from datetime import UTC, datetime

    from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
    from fastapi import HTTPException
    from fastapi.responses import JSONResponse

    from hypermesh_service.host_registration import get_session_maker, owner
    from hypermesh_service.identity_authority import load_host_member
    from hypermesh_service.internal_auth import require_internal_settle
    from hypermesh_service.payment_outcome_api import require_payment_read
    from hypermesh_service.tenant import require_tenant_id

    if request.headers.get("X-Payment-Owner-Read") == "1":
        tenant_id = require_payment_read(request)
        request.state.tenant_id = tenant_id
    else:
        require_internal_settle(request)
        tenant_id = require_tenant_id(request)
    response.headers["Cache-Control"] = "no-store"
    async with get_session_maker()() as session, session.begin():
        await set_current_tenant_id_guc(session, tenant_id)
        try:
            # No email fallback: background authority requires the exact durable sub.
            member = await load_host_member(session, tenant_id, keycloak_sub=body.subject)
            if member is None or member.keycloak_sub != body.subject:
                raise HTTPException(403, "Subject-bound host owner required")
            org_id = await owner(
                session,
                tenant_id,
                {"sub": body.subject},
                expected_member_id=str(member.id),
            )
            if org_id != body.host_org_id:
                raise HTTPException(403, "Host owner organization does not match")
        except HTTPException as exc:
            if exc.status_code != 403:
                raise
            # Only after the service credential was accepted: distinguish a
            # durable owner-scope loss from browser-token or service auth errors.
            return JSONResponse(
                status_code=403,
                headers={"Cache-Control": "no-store"},
                content={
                    "code": "host_owner_revoked",
                    "source": "hypermesh_host_management",
                    "tenant_id": str(tenant_id),
                    "host_org_id": str(body.host_org_id),
                    "subject": body.subject,
                    "observed_at": datetime.now(UTC).isoformat(),
                },
            )
        return {
            "source": "hypermesh_host_management",
            "tenant_id": str(tenant_id),
            "host_org_id": str(org_id),
            "subject": body.subject,
            "member_id": str(member.id),
            "active": True,
            "observed_at": datetime.now(UTC),
        }
