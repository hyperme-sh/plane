"""Tenant user lists and role changes for the authorized User service."""
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_TENANT_DIRECTORY, USER_TENANT_ROLE
from hypermesh_service.directory_reads import DirectoryQuery, Search, snapshot
from hypermesh_service.private_data import Subject, database, result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


USER_FIELDS = """
    id::text AS id, tenant_id::text AS tenant_id, email, first_name, last_name,
    gender, is_active, deleted_at, sociacl_attributes, role_id::text AS role_id
"""


class TenantUsers(Search):
    limit: int = Field(default=50, strict=True, ge=0, le=500)


@router.post("/tenant-users")
def tenant_users(body: TenantUsers, request: Request):
    params = body.model_dump()
    source = " FROM users WHERE tenant_id=:tenant_id AND deleted_at IS NULL"
    term = (body.q or "").strip()
    if term:
        params["term"] = f"%{term}%"
        source += " AND (email ILIKE :term OR first_name ILIKE :term OR last_name ILIKE :term)"
    with snapshot(request, body.tenant_id, USER_TENANT_DIRECTORY) as db:
        total = db.scalar(text("SELECT count(*)" + source), params)
        rows = db.execute(text("SELECT " + USER_FIELDS + source + " ORDER BY email, id LIMIT :limit OFFSET :offset"),
                          params)
        items = [dict(row) for row in rows.mappings()]
    return result(**body.model_dump(mode="json"), items=items, total=total)


class RoleChange(DirectoryQuery):
    user_id: UUID
    role_id: UUID
    operation: Literal["assign", "remove"]


def change_role(db, body):
    params = body.model_dump()
    db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": str(body.tenant_id)})
    if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant_id AND is_active FOR SHARE"), params):
        raise HTTPException(403, "Tenant unavailable")
    user = db.execute(text("""
        SELECT role_id FROM users WHERE tenant_id=:tenant_id AND id=:user_id AND deleted_at IS NULL
        FOR UPDATE
    """), params).one_or_none()
    if user is None:
        raise HTTPException(404, "User not found")
    assigning = body.operation == "assign"
    if not assigning and user.role_id != body.role_id:
        raise HTTPException(409, "User does not have this role assigned")
    if not db.scalar(text("SELECT id FROM roles WHERE tenant_id=:tenant_id AND id=:role_id FOR SHARE"), params):
        raise HTTPException(424, "Role not found")
    if assigning and user.role_id == body.role_id:
        raise HTTPException(409, "User already has this role assigned")
    params["new_role"] = body.role_id if assigning else None
    return db.execute(text("""
        UPDATE users SET role_id=:new_role, updated_at=now()
        WHERE tenant_id=:tenant_id AND id=:user_id AND deleted_at IS NULL
        RETURNING
    """ + USER_FIELDS), params).mappings().one()


@router.post("/tenant-role")
def tenant_role(body: RoleChange, request: Request):
    engine = database(request, USER_TENANT_ROLE)
    if not body.tenant_id.int or request.headers.getlist("x-tenant-id") != [str(body.tenant_id)]:
        raise HTTPException(403, "Role tenant mismatch")
    try:
        with engine.begin() as db:
            row = change_role(db, body)
            return result(**body.model_dump(mode="json"), user=dict(row))
    except SQLAlchemyError:
        raise HTTPException(503, "Role change unavailable") from None


class TenantProfile(DirectoryQuery):
    subject: str = Field(min_length=1, max_length=512)


@router.post("/tenant-profile")
def tenant_profile(body: TenantProfile, request: Request):
    if not body.subject.strip() or "\x00" in body.subject:
        raise HTTPException(422, "Verified subject required")
    with snapshot(request, body.tenant_id, USER_TENANT_DIRECTORY) as db:
        row = db.execute(text("SELECT " + USER_FIELDS + """
            FROM users WHERE tenant_id=:tenant_id AND keycloak_sub=:subject
              AND is_active AND deleted_at IS NULL
        """), body.model_dump()).mappings().one_or_none()
        return result(**body.model_dump(mode="json"), user=dict(row) if row is not None else None)


class TenantProfiles(Subject):
    tenant_ids: list[UUID] = Field(min_length=1, max_length=128)


@router.post("/tenant-profiles")
def tenant_profiles(body: TenantProfiles, request: Request):
    engine = database(request, USER_TENANT_DIRECTORY)
    ids = body.tenant_ids
    if (not body.subject.strip() or "\x00" in body.subject or any(not t.int for t in ids)
            or len(set(ids)) != len(ids)):
        raise HTTPException(422, "Distinct tenants and verified subject required")
    if (request.headers.getlist("x-tenant-ids") != [",".join(map(str, ids))]
            or "x-tenant-id" in request.headers):
        raise HTTPException(403, "Directory tenants mismatch")
    active = []
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            for tenant in ids:
                db.execute(text("SELECT set_config('app.current_tenant_id', :id, true)"), {"id": str(tenant)})
                active.append(db.scalar(text("""
                    SELECT EXISTS(SELECT 1 FROM users u JOIN tenants t ON t.id=u.tenant_id
                      WHERE t.id=:tenant AND t.is_active AND u.keycloak_sub=:subject
                        AND u.is_active AND u.deleted_at IS NULL)
                """), {"tenant": tenant, "subject": body.subject}))
    except SQLAlchemyError:
        raise HTTPException(503, "Directory unavailable") from None
    return result(**body.model_dump(mode="json"), active=active)
