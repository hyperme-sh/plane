from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

from fastapi import FastAPI
import httpx
import pytest

from hypermesh_service import gateway_peer_owner as owners


@pytest.fixture
def peer_api(monkeypatch):
    tenant, gateway, tunnel = uuid4(), uuid4(), uuid4()
    session = AsyncMock()

    @asynccontextmanager
    async def transaction(scope):
        assert scope == tenant
        yield session

    app = FastAPI()
    app.include_router(owners.router)
    app.state.hm_store = SimpleNamespace(gateway_by_secret=lambda scope, token:
        SimpleNamespace(id=gateway, tenant_id=tenant)
        if scope == tenant and token == "hm_gw_test" else None)
    monkeypatch.setattr(owners, "transaction", transaction)
    monkeypatch.setattr(owners, "time", lambda: 1000)
    return (app, session, tenant, gateway, tunnel)


async def test_only_fresh_authenticated_observations_reach_postgres(peer_api):
    app, session, tenant, gateway, tunnel = peer_api
    headers = {"X-Tenant-ID": str(tenant), "Authorization": "Bearer hm_gw_test"}
    body = {"replica": "spanogw000001", "handshake_epoch": 995, "peer_public_key": "A" * 43 + "="}
    path = f"/hypermesh/gateway/tunnels/{tunnel}/peer-owner"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://plane.test") as client:
        for epoch in (820, 1001):
            assert (await client.put(path, headers=headers, json=body | {"handshake_epoch": epoch})).status_code == 422
        assert (await client.put(path, headers=headers, json=body | {"replica": "other.example"})).status_code == 422
        assert (await client.put(path, headers=headers | {"X-Tenant-ID": str(uuid4())}, json=body)).status_code == 401
        session.execute.assert_not_awaited()
        assert (await client.put(path, headers=headers, json=body)).status_code == 204
        session.execute.assert_awaited_once_with(owners._REPORT, {
            "tenant": tenant, "gateway": gateway, "tunnel": tunnel,
            "replica": body["replica"], "epoch": 995, "peer": body["peer_public_key"],
        })
        result = Mock()
        session.execute.return_value = result
        result.mappings.return_value.one_or_none.return_value = None
        assert (await client.get(path, headers=headers)).status_code == 404
        result.mappings.return_value.one_or_none.return_value = body
        read = await client.get(path, headers=headers)
        assert read.json() == body
        assert read.headers["Cache-Control"] == "no-store"
        session.execute.assert_awaited_with(owners._READ, {
            "tenant": tenant, "gateway": gateway, "tunnel": tunnel, "cutoff": 820,
        })
