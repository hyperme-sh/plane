"""Use one pooled connection per request, including the tenant SQL middleware."""

from contextlib import asynccontextmanager

from controlplane_tenancy.db_session import get_db_session, get_session_maker
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from fastapi import HTTPException
from sqlalchemy.exc import SQLAlchemyError


@asynccontextmanager
async def transaction(tenant_id, *, release=False):
    try:
        scoped = get_db_session()
    except RuntimeError:
        scoped = None
    if scoped is not None:
        try:
            async with unit(scoped, tenant_id):
                yield scoped
        finally:
            if not release:
                await set_current_tenant_id_guc(scoped, tenant_id)
    else:
        async with get_session_maker()() as session, unit(session, tenant_id):
            yield session


@asynccontextmanager
async def unit(session, tenant_id):
    try:
        await set_current_tenant_id_guc(session, tenant_id)
        yield
        await session.commit()
    except SQLAlchemyError:
        await session.rollback()
        raise HTTPException(503, "Private model state is unavailable") from None
    except BaseException:
        await session.rollback()
        raise
