"""Durable identity reservation. It grants no group, API key or host authority."""
import uuid
import os

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from controlplane_api.config import settings
from controlplane_identity.internal_token import request_has_internal_token
from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.directory import SqlOrganizationRepository
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.identity_authority import relation_present, tenant_is_active
from host_binding_store import bind_organization, lock_identity, organization_id

router = APIRouter(prefix="/hypermesh/internal", tags=["host-binding-owner"])


class BindingRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: uuid.UUID
    subject: str = Field(min_length=1, max_length=512)

    @field_validator("subject")
    @classmethod
    def nonblank_subject(cls, value):
        if not value.strip():
            raise ValueError("Verified subject required")
        return value


def require_binding_service(request: Request):
    expected = settings.host_binding_internal_token.strip()
    if len(expected) < 32:
        raise HTTPException(503, "Host binding credential is not configured")
    if not request_has_internal_token(request, expected):
        raise HTTPException(401, "Host binding service credential required")


@router.post("/host-organization", dependencies=[Depends(require_binding_service)])
async def resolve_host_organization(request: Request, body: BindingRequest):
    if request.headers.get("X-Tenant-ID") != str(body.tenant_id):
        raise HTTPException(403, "Tenant header must match the owner request")
    if os.environ.get('USER_SCOPED_AUTHORITY_REQUIRED') == '1':
        from hypermesh_service.host_organization_authority import resolve
        fact = await resolve(body.tenant_id,body.subject)
        async with get_session_maker()() as session:
            async with session.begin():
                await set_current_tenant_id_guc(session,body.tenant_id)
                await lock_identity(session,body.tenant_id,body.subject)
                bound = await organization_id(session,body.tenant_id,body.subject)
                if bound is not None and bound != fact.organization_id:
                    raise HTTPException(409,'Existing host organization differs from configured authority')
                if bound is None:
                    await bind_organization(session,body.tenant_id,body.subject,fact.organization_id)
        return {'tenant_id':str(body.tenant_id),'subject':body.subject,
                'organization_id':str(fact.organization_id)}
    async with get_session_maker()() as session:
        async with session.begin():
            await set_current_tenant_id_guc(session, body.tenant_id)
            if await tenant_is_active(session, body.tenant_id, claims={"sub": body.subject}) is None:
                raise HTTPException(404, "Tenant not found")
            await lock_identity(session, body.tenant_id, body.subject)
            bound = await organization_id(session, body.tenant_id, body.subject)
            if not await relation_present(session, 'organizations'):
                if bound is None:
                    bound = uuid.uuid4()
                    await bind_organization(session, body.tenant_id, body.subject, bound)
                org_id = bound
            else:
                orgs = SqlOrganizationRepository(session)
                org = await orgs.get(body.tenant_id, bound) if bound is not None else None
                if org is None:
                    new_id = uuid.uuid4()
                    org = await orgs.create(body.tenant_id, f"Host {new_id}", organization_id=new_id)
                    await bind_organization(session, body.tenant_id, body.subject, org.id)
                org_id = org.id
        # The owner commits the reservation before acknowledging. Lost replies
        # recover the same immutable subject binding; auth alone grants roles.
        return {"tenant_id": str(body.tenant_id), "subject": body.subject,
                "organization_id": str(org_id)}
