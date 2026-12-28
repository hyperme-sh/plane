"""Create a tenant group with its local role in one transaction."""
from uuid import UUID, uuid4

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.data_credentials import USER_GROUP_CREATE
from hypermesh_service.private_data import database, result

router = APIRouter(prefix="/hypermesh/internal/user", include_in_schema=False)


class CreateGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID
    role_id: UUID
    name: str = Field(min_length=1, max_length=255)
    description: str | None = Field(default=None, max_length=2000)


@router.post("/group-create")
def create_group(body: CreateGroup, request: Request):
    engine = database(request, USER_GROUP_CREATE)
    tenant = str(body.tenant_id)
    if not body.tenant_id.int or request.headers.getlist("x-tenant-id") != [tenant]:
        raise HTTPException(403, "Group tenant mismatch")
    params = dict(body.model_dump(), group_id=uuid4())
    try:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"), {"tenant": tenant})
            if not db.scalar(text("""
                SELECT id FROM tenants WHERE id=:tenant_id AND is_active FOR SHARE
            """), params):
                raise HTTPException(403, "Group tenant unavailable")
            if not db.scalar(text("""
                SELECT id FROM roles WHERE tenant_id=:tenant_id AND id=:role_id FOR SHARE
            """), params):
                raise HTTPException(404, "Role not found")
            row = db.execute(text("""
                INSERT INTO groups (id, tenant_id, name, description, role_id)
                VALUES (:group_id, :tenant_id, :name, :description, :role_id)
                ON CONFLICT (tenant_id, name) DO NOTHING
                RETURNING id::text, tenant_id::text, name, description, role_id::text
            """), params).mappings().one_or_none()
            if row is None:
                raise HTTPException(409, "Group already exists")
        return result(**dict(row))
    except SQLAlchemyError:
        raise HTTPException(503, "Group creation unavailable") from None
