"""Private directory projections. User authorizes each caller before lookup."""
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy import text

from hypermesh_service.data_credentials import USER_GROUP_DIRECTORY
from hypermesh_service.directory_reads import DirectoryQuery, Page, Search, snapshot
from hypermesh_service.private_data import result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class Members(Page):
    group_id: UUID


class Detail(DirectoryQuery):
    group_id: UUID


class Groups(DirectoryQuery):
    user_id: UUID


MEMBERS = """
    FROM user_group_memberships m
    JOIN users u ON u.id=m.user_id AND u.tenant_id=m.tenant_id
    WHERE m.tenant_id=:tenant_id AND m.group_id=:group_id AND u.deleted_at IS NULL
"""


@router.post("/group-members")
def group_members(body: Members, request: Request):
    params = body.model_dump()
    with snapshot(request, body.tenant_id, USER_GROUP_DIRECTORY) as db:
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
    with snapshot(request, body.tenant_id, USER_GROUP_DIRECTORY) as db:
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
    with snapshot(request, body.tenant_id, USER_GROUP_DIRECTORY) as db:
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
    with snapshot(request, body.tenant_id, USER_GROUP_DIRECTORY) as db:
        total = db.scalar(text("SELECT count(*) " + MATCHING_GROUPS), params)
        rows = db.execute(text("""
            SELECT id::text, tenant_id::text, name, description, role_id::text
        """ + MATCHING_GROUPS + " ORDER BY name,id LIMIT :limit OFFSET :offset"), params).mappings()
        items = [dict(row) for row in rows]
    return result(tenant_id=str(body.tenant_id), q=body.q, items=items, total=total,
                  limit=body.limit, offset=body.offset)
