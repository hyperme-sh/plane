"""Tenant-wide and member-specific organization reads for authorized User routes."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import text

from hypermesh_service.data_credentials import USER_ORG_DIRECTORY
from hypermesh_service.directory_reads import DirectoryQuery, Search, snapshot
from hypermesh_service.private_data import result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class Detail(DirectoryQuery):
    organization_id: UUID


@router.post("/organization-detail")
def detail(body: Detail, request: Request):
    with snapshot(request, body.tenant_id, USER_ORG_DIRECTORY) as db:
        row = db.execute(text("""
            SELECT id::text, tenant_id::text, legal_name FROM organizations
            WHERE tenant_id=:tenant_id AND id=:organization_id
        """), body.model_dump()).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Organization not found")
        return result(**dict(row))


MATCHES = " FROM organizations WHERE tenant_id=:tenant_id AND legal_name ILIKE :pattern"


@router.post("/organization-search")
def search(body: Search, request: Request):
    with snapshot(request, body.tenant_id, USER_ORG_DIRECTORY) as db:
        return organization_page(db, body)


def organization_page(db, body):
    params = dict(body.model_dump(), pattern="%" + (body.q or "").strip() + "%")
    total = db.scalar(text("SELECT count(*)" + MATCHES), params)
    rows = db.execute(text("SELECT id::text, tenant_id::text, legal_name" + MATCHES +
                           " ORDER BY legal_name,id LIMIT :limit OFFSET :offset"), params).mappings()
    items = [dict(row) for row in rows]
    return result(tenant_id=str(body.tenant_id), q=body.q, limit=body.limit, offset=body.offset,
                  total=total, items=items)


class MemberSearch(Search):
    subject: str = Field(min_length=1, max_length=512)


MEMBER_MATCHES = """
    FROM organizations o JOIN identity_org_memberships m
      ON m.tenant_id=o.tenant_id AND m.organization_id=o.id
    WHERE o.tenant_id=:tenant_id AND m.user_id=:member AND m.active
      AND lower(o.legal_name) LIKE lower(:pattern)
"""


@router.post("/member-organizations")
def member_organizations(body: MemberSearch, request: Request):
    if not body.subject.strip() or "\x00" in body.subject:
        raise HTTPException(422, "Verified subject required")
    with snapshot(request, body.tenant_id, USER_ORG_DIRECTORY) as db:
        member = db.scalar(text("""
            SELECT id FROM users WHERE tenant_id=:tenant_id AND keycloak_sub=:subject
              AND is_active AND deleted_at IS NULL
        """), body.model_dump())
        query = body.model_dump(mode="json")
        if member is None:
            return result(**query, profile_active=False, total=0, items=[])
        params = dict(body.model_dump(), member=member, pattern="%" + (body.q or "") + "%")
        total = db.scalar(text("SELECT count(*)" + MEMBER_MATCHES), params)
        rows = db.execute(text("SELECT o.id::text, o.tenant_id::text, o.legal_name" + MEMBER_MATCHES +
                               " ORDER BY o.legal_name,o.id LIMIT :limit OFFSET :offset"), params).mappings()
        return result(**query, profile_active=True, total=total, items=[dict(row) for row in rows])
