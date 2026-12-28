"""Private directory projections. User authorizes each caller before lookup."""
from contextlib import contextmanager
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service.private_data import database


class DirectoryQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID


class Page(DirectoryQuery):
    limit: int = Field(default=50, strict=True, ge=1, le=500)
    offset: int = Field(default=0, strict=True, ge=0, le=2**63 - 1)


class Search(Page):
    q: str | None = Field(default=None, max_length=256)


@contextmanager
def snapshot(request, tenant, credential):
    engine = database(request, credential)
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
