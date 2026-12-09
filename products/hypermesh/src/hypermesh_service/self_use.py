"""Organization self-use membership, independently of permission to manage hosts."""
from contextlib import asynccontextmanager
import uuid

from fastapi import APIRouter, HTTPException, Request, Response
from sqlalchemy import delete, select, func
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import SQLAlchemyError

from controlplane_tenancy.db_session import get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service.identity_authority import load_host_member, subject_banned, tenant_is_active
from hypermesh_service.host_registration import owner
from hypermesh_service.lease_auth import _tenant_session_claims
from hypermesh_service.site_auth import bearer_secret
from hypermesh_service.tenant import require_tenant_id
from hypermesh_service.models import HostOrganizationBinding, HypermeshSelfUseMember

router = APIRouter(prefix="/hypermesh/self-use-members", tags=["self-use"])


def _claims(request, tenant):
    claims = _tenant_session_claims(bearer_secret(request) or "")
    if not claims or str(claims.get("tenant_id")) != str(tenant) or not claims.get("sub"):
        raise HTTPException(403, "Self-use requires a verified tenant-session identity")
    try:
        uuid.UUID(claims["sub"])
    except (ValueError, TypeError):
        raise HTTPException(403, "Self-use requires a bound person identity") from None
    return claims


@asynccontextmanager
async def _session(tenant):
    try:
        async with get_session_maker()() as session:
            await set_current_tenant_id_guc(session, tenant)
            yield session
    except SQLAlchemyError:
        raise HTTPException(503, "Self-use membership could not be checked; retry") from None


async def _active_member(session, tenant, subject):
    member = await load_host_member(session, tenant, keycloak_sub=str(subject))
    if (not await tenant_is_active(session, tenant, claims={"sub": str(subject)}) or member is None or not member.is_active
            or member.keycloak_sub != str(subject)):
        raise HTTPException(403, "Active subject-bound organization membership required")
    if await subject_banned(session, tenant, users=[member.id, uuid.UUID(str(subject))], groups=member.group_ids):
        raise HTTPException(403, "Self-use membership is blocked by an active ban")
    return member


async def member_organization(tenant, claims, organization):
    """Recheck durable identity and owner-approved membership on every request."""
    async with _session(tenant) as session:
        await _active_member(session, tenant, claims["sub"])
        binding = await session.scalar(select(HostOrganizationBinding).where(
            HostOrganizationBinding.tenant_id == tenant,
            HostOrganizationBinding.organization_id == organization))
        if binding is None:
            raise HTTPException(403, "Host organization has no verified owner")
        if binding.keycloak_sub == claims["sub"]:
            if await owner(session, tenant, claims) != organization:
                raise HTTPException(403, "Host organization differs")
            return organization
        granted = await session.scalar(select(HypermeshSelfUseMember).where(
            HypermeshSelfUseMember.tenant_id == tenant,
            HypermeshSelfUseMember.host_org_id == organization,
            HypermeshSelfUseMember.member_subject == uuid.UUID(claims["sub"])))
        if granted is None or str(granted.granted_by) != binding.keycloak_sub:
            raise HTTPException(403, "Verified owner organization membership required")
        return organization


async def verify_self_use(request, tenant, device_id, store):
    claims = _claims(request, tenant)
    store.reload_host_eligibility(tenant)
    device = store.devices_for(tenant).get(device_id)
    if device is None:
        raise HTTPException(404, "Device not found")
    if not device.enrolled:
        raise HTTPException(403, "Self-use requires an enrolled host")
    return await member_organization(tenant, claims, device.host_org_id)


@router.get("", response_model=list[uuid.UUID],
    description="List self-use members. Verified host-owner tenant-session required.",
    openapi_extra={"security": [{"BearerAuth": []}]})
async def list_members(request: Request):
    tenant = require_tenant_id(request)
    claims = _claims(request, tenant)
    async with _session(tenant) as session:
        org = await owner(session, tenant, claims)
        return list(await session.scalars(select(HypermeshSelfUseMember.member_subject).where(
            HypermeshSelfUseMember.tenant_id == tenant, HypermeshSelfUseMember.host_org_id == org)))


@router.put("/{member_subject}", status_code=204, response_class=Response,
    description="Approve an active organization member. Verified host-owner tenant-session required.",
    openapi_extra={"security": [{"BearerAuth": []}]})
async def grant_member(request: Request, member_subject: uuid.UUID):
    tenant = require_tenant_id(request)
    claims = _claims(request, tenant)
    async with _session(tenant) as session:
        org = await owner(session, tenant, claims)
        await _active_member(session, tenant, member_subject)
        await session.execute(insert(HypermeshSelfUseMember).values(
            tenant_id=tenant, host_org_id=org, member_subject=member_subject,
            granted_by=uuid.UUID(claims["sub"])).on_conflict_do_update(
                index_elements=["tenant_id", "host_org_id", "member_subject"],
                set_={"granted_by": uuid.UUID(claims["sub"]), "created_at": func.now()}))
        await session.commit()
    return Response(status_code=204)


@router.delete("/{member_subject}", status_code=204, response_class=Response,
    description="Revoke self-use membership. Verified host-owner tenant-session required.",
    openapi_extra={"security": [{"BearerAuth": []}]})
async def revoke_member(request: Request, member_subject: uuid.UUID):
    tenant = require_tenant_id(request)
    claims = _claims(request, tenant)
    async with _session(tenant) as session:
        org = await owner(session, tenant, claims)
        await session.execute(delete(HypermeshSelfUseMember).where(
            HypermeshSelfUseMember.tenant_id == tenant, HypermeshSelfUseMember.host_org_id == org,
            HypermeshSelfUseMember.member_subject == member_subject))
        await session.commit()
    return Response(status_code=204)
