"""Tenant user lists for the authorized User service."""
from fastapi import APIRouter, Request
from pydantic import Field
from sqlalchemy import text

from hypermesh_service.data_credentials import USER_TENANT_DIRECTORY
from hypermesh_service.directory_reads import Search, snapshot
from hypermesh_service.private_data import result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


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
        rows = db.execute(text("""
            SELECT id::text AS id, tenant_id::text AS tenant_id, email, first_name, last_name,
                   gender, is_active, deleted_at, sociacl_attributes, role_id::text AS role_id
        """ + source + " ORDER BY email, id LIMIT :limit OFFSET :offset"), params)
        items = [dict(row) for row in rows.mappings()]
    return result(**body.model_dump(mode="json"), items=items, total=total)
