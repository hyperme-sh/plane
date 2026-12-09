"""Upload and scanner requests must reuse the middleware's pooled connection."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from controlplane_tenancy.db_session import reset_db_session, set_db_session
from fastapi import HTTPException, Response
from hypermesh_service.private_models import routes, scan_routes


@pytest.mark.parametrize("kind", ["upload", "scan"])
async def test_one_request_reserves_one_connection(monkeypatch, kind):
    service = routes if kind == "upload" else scan_routes
    tenant = uuid.uuid4()
    monkeypatch.setattr(service, "get_session_maker", lambda: pytest.fail("reserved a second connection"))
    monkeypatch.setattr(routes, "principal", lambda request: (tenant, "owner"))
    monkeypatch.setattr(routes, "get_active_tenant_role_member", AsyncMock(return_value=object()))
    session = SimpleNamespace(execute=AsyncMock(), commit=AsyncMock(), rollback=AsyncMock())
    token = set_db_session(session)
    try:
        def unit():
            return routes.transaction(None, Response()) if kind == "upload" else scan_routes.transaction(tenant)
        async with unit() as used:
            assert (used[0] if kind == "upload" else used) is session
        session.commit.assert_awaited_once()
        with pytest.raises(HTTPException):
            async with unit():
                raise HTTPException(403)
        session.rollback.assert_awaited_once()
    finally:
        reset_db_session(token)
