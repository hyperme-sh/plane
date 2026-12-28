"""User checks administrator authority and provider proof before linking."""
from contextlib import contextmanager
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field, field_validator
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_IDP_READ, USER_IDP_WRITE, USER_ORG_CREATE
from hypermesh_service.directory_reads import DirectoryQuery, snapshot
from hypermesh_service.organization_directory import Detail
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class Create(DirectoryQuery):
    legal_name: str = Field(min_length=1, max_length=512)


class Match(DirectoryQuery):
    provider: Literal["google", "microsoft", "github"]
    external_key: str = Field(min_length=1, max_length=256)

    @field_validator("external_key")
    @classmethod
    def canonical(cls, value, info):
        if value != value.strip().lower() or (info.data.get("provider") == "google" and value.endswith(".")):
            raise ValueError("Expected a normalized organization key")
        return value


class Link(Match):
    organization_id: UUID
    linked_by_sub: str = Field(min_length=1, max_length=512)


class Remove(Detail):
    link_id: UUID


@contextmanager
def write(request, tenant, credential):
    engine = database(request, credential)
    if not tenant.int or request.headers.getlist("x-tenant-id") != [str(tenant)]:
        raise HTTPException(403, "Organization tenant mismatch")
    try:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": str(tenant)})
            if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant AND is_active FOR SHARE"),
                             {"tenant": tenant}):
                raise HTTPException(403, "Inactive tenant")
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Organization write unavailable") from None


@router.post("/organization-create")
def create(body: Create, request: Request):
    with write(request, body.tenant_id, USER_ORG_CREATE) as db:
        row = db.execute(text("""
            INSERT INTO organizations (id, tenant_id, legal_name) VALUES (:id, :tenant_id, :legal_name)
            ON CONFLICT (tenant_id, legal_name) DO NOTHING
            RETURNING id::text, tenant_id::text, legal_name
        """), dict(body.model_dump(), id=uuid4())).mappings().one_or_none()
        if row is None:
            raise HTTPException(409, "Organization already exists")
    return result(**dict(row))


COLUMNS = "id::text, tenant_id::text, organization_id::text, provider, external_key"
BY_ORG = "SELECT id FROM organizations WHERE tenant_id=:tenant_id AND id=:organization_id"


@router.post("/organization-idp/list")
def links(body: Detail, request: Request):
    params = body.model_dump()
    with snapshot(request, body.tenant_id, USER_IDP_READ) as db:
        if not db.scalar(text(BY_ORG), params):
            raise HTTPException(404, "Organization not found")
        rows = db.execute(text("SELECT " + COLUMNS + """
            FROM organization_idp_links WHERE tenant_id=:tenant_id AND organization_id=:organization_id
            ORDER BY provider, external_key
        """), params).mappings()
        return result(tenant_id=str(body.tenant_id), organization_id=str(body.organization_id),
                      items=[dict(row) for row in rows])


@router.post("/organization-idp/match")
def match(body: Match, request: Request):
    with snapshot(request, body.tenant_id, USER_IDP_READ) as db:
        row = db.execute(text("SELECT " + COLUMNS + """
            FROM organization_idp_links WHERE tenant_id=:tenant_id AND provider=:provider
              AND external_key=:external_key AND organization_id IN
              (SELECT id FROM organizations WHERE tenant_id=:tenant_id)
        """), body.model_dump()).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Link not found")
        return result(**dict(row))


@router.post("/organization-idp/link")
def link(body: Link, request: Request):
    params = dict(body.model_dump(), id=uuid4())
    with write(request, body.tenant_id, USER_IDP_WRITE) as db:
        if not db.scalar(text(BY_ORG + " FOR SHARE"), params):
            raise HTTPException(404, "Organization not found")
        row = db.execute(text("""
            INSERT INTO organization_idp_links (id, tenant_id, organization_id, provider, external_key, linked_by_sub)
            VALUES (:id, :tenant_id, :organization_id, :provider, :external_key, :linked_by_sub)
            ON CONFLICT (tenant_id, provider, external_key) DO NOTHING RETURNING
        """ + COLUMNS), params).mappings().one_or_none()
        if row is None:
            raise HTTPException(409, "Organization already linked")
    return result(**dict(row))


@router.post("/organization-idp/unlink")
def unlink(body: Remove, request: Request):
    with write(request, body.tenant_id, USER_IDP_WRITE) as db:
        removed = db.scalar(text("""
            DELETE FROM organization_idp_links WHERE tenant_id=:tenant_id
              AND organization_id=:organization_id AND id=:link_id RETURNING id
        """), body.model_dump())
        if removed is None:
            raise HTTPException(404, "Link not found")
    return result(**body.model_dump(mode="json"))
