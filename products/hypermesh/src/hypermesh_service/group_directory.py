"""Private directory projections. User authorizes each caller before lookup."""
from contextlib import contextmanager
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_GROUP_DIRECTORY
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class DirectoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID


class Page(DirectoryQuery):
    limit: int = Field(default=50, strict=True, ge=1, le=500)
    offset: int = Field(default=0, strict=True, ge=0, le=2**63 - 1)


class Members(Page):
    group_id: UUID


class Search(Page):
    q: str | None = Field(default=None, max_length=256)


class Detail(DirectoryQuery):
    group_id: UUID


class Groups(DirectoryQuery):
    user_id: UUID


@contextmanager
def snapshot(request, tenant):
    engine = database(request, USER_GROUP_DIRECTORY)
    if not tenant.int or request.headers.getlist("x-tenant-id") != [str(tenant)]:
        raise HTTPException(403, "Directory tenant mismatch")
    try:
        with engine.begin() as db:
            db.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY"))
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": str(tenant)})
            if not db.scalar(text("SELECT id FROM tenants WHERE id=:tenant AND is_active"), {"tenant": tenant}):
                raise HTTPException(403, "Directory tenant unavailable")
            yield db
    except SQLAlchemyError:
        raise HTTPException(503, "Directory unavailable") from None


MEMBERS = """
    FROM user_group_memberships m
    JOIN users u ON u.id=m.user_id AND u.tenant_id=m.tenant_id
    WHERE m.tenant_id=:tenant_id AND m.group_id=:group_id AND u.deleted_at IS NULL
"""


@router.post("/group-members")
def group_members(body: Members, request: Request):
    params = body.model_dump()
    with snapshot(request, body.tenant_id) as db:
        name = db.scalar(text("SELECT name FROM groups WHERE tenant_id=:tenant_id AND id=:group_id"), params)
        if name is None:
            raise HTTPException(404, "Group not found")
        total = db.scalar(text("SELECT count(*) " + MEMBERS), params)
        rows = db.execute(text("""
            SELECT u.id::text AS user_id, u.email, u.first_name, u.last_name,
                   u.is_active, u.role_id::text AS role_id
        """ + MEMBERS + " ORDER BY u.email,u.id LIMIT :limit OFFSET :offset"), params).mappings()
        items = [dict(row, group_id=str(body.group_id), group_name=name) for row in rows]
    return result(tenant_id=str(body.tenant_id), group_id=str(body.group_id), items=items,
                  total=total, limit=body.limit, offset=body.offset)


@router.post("/user-groups")
def user_groups(body: Groups, request: Request):
    params = body.model_dump()
    with snapshot(request, body.tenant_id) as db:
        if not db.scalar(text("""
            SELECT id FROM users WHERE tenant_id=:tenant_id AND id=:user_id AND deleted_at IS NULL
        """), params):
            raise HTTPException(404, "User not found")
        rows = db.execute(text("""
            SELECT g.id::text AS id, g.tenant_id::text AS tenant_id, g.name,
                   g.description, g.role_id::text AS role_id
            FROM user_group_memberships m
            JOIN groups g ON g.id=m.group_id AND g.tenant_id=m.tenant_id
            WHERE m.tenant_id=:tenant_id AND m.user_id=:user_id
            ORDER BY g.name,g.id
        """), params).mappings()
        items = [dict(row) for row in rows]
    return result(tenant_id=str(body.tenant_id), user_id=str(body.user_id), items=items)


@router.post("/group-detail")
def group_detail(body: Detail, request: Request):
    with snapshot(request, body.tenant_id) as db:
        row = db.execute(text("""
            SELECT id::text, tenant_id::text, name, description, role_id::text
            FROM groups WHERE tenant_id=:tenant_id AND id=:group_id
        """), body.model_dump()).mappings().one_or_none()
        if row is None:
            raise HTTPException(404, "Group not found")
        return result(**dict(row))


MATCHING_GROUPS = """
    FROM groups WHERE tenant_id=:tenant_id
      AND (name ILIKE :pattern OR description ILIKE :pattern)
"""


@router.post("/group-search")
def group_search(body: Search, request: Request):
    params = dict(body.model_dump(), pattern="%" + (body.q or "").strip() + "%")
    with snapshot(request, body.tenant_id) as db:
        total = db.scalar(text("SELECT count(*) " + MATCHING_GROUPS), params)
        rows = db.execute(text("""
            SELECT id::text, tenant_id::text, name, description, role_id::text
        """ + MATCHING_GROUPS + " ORDER BY name,id LIMIT :limit OFFSET :offset"), params).mappings()
        items = [dict(row) for row in rows]
    return result(tenant_id=str(body.tenant_id), q=body.q, items=items, total=total,
                  limit=body.limit, offset=body.offset)
