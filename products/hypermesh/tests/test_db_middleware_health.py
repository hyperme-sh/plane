from unittest.mock import Mock

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from controlplane_api.health import router as health_router
from hypermesh_service import middleware


@pytest.mark.asyncio
async def test_process_health_does_not_open_database_session(monkeypatch):
    monkeypatch.delenv("CPEDGE_HYPERMESH_SERVICE_URL", raising=False)
    session_maker = Mock(side_effect=RuntimeError("database unavailable"))
    monkeypatch.setattr(middleware, "get_session_maker", session_maker)
    app = FastAPI()
    app.include_router(health_router, prefix="/api/v1")
    app.add_middleware(middleware.HypermeshServiceDbMiddleware)

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/v1/health", follow_redirects=True)
        assert response.status_code == 200
        assert response.json() == {"status": "Ok"}
        session_maker.assert_not_called()

        with pytest.raises(RuntimeError, match="database unavailable"):
            await client.get("/api/v1/hypermesh/catalog")
        session_maker.assert_called_once()
