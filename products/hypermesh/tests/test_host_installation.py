import httpx
import pytest
from fastapi import FastAPI

from api.core.config import settings
from hypermesh_service.interfaces.api.bootstrap_routes import installation_router
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID


@pytest.mark.asyncio
async def test_public_installation_metadata(monkeypatch):
    app = FastAPI()
    app.include_router(installation_router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://test") as client:
        for issuer in ("https://auth.test.hyperme.sh/realms/controlplane", "https://auth.hyperme.sh/realms/controlplane"):
            monkeypatch.setattr(settings, "keycloak_issuer", issuer)
            response = await client.get("/api/v1/hypermesh/public/host-installation")
            assert response.status_code == 200
            assert response.json() == {"schema": 1, "tenant_id": str(MARKETPLACE_TENANT_ID), "issuer": issuer}
            assert response.headers["cache-control"] == "no-store"
        monkeypatch.setattr(settings, "keycloak_issuer", "http://internal/realm")
        assert (await client.get("/api/v1/hypermesh/public/host-installation")).status_code == 503
        assert (await client.post("/api/v1/hypermesh/public/host-installation")).status_code == 405
