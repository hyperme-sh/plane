import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
import httpx

from hypermesh_service import gateway_router_documents as documents


async def test_caller_writes_require_gateway_scope_and_current_revision(monkeypatch):
    tenant, gateway = uuid4(), uuid4()
    headers = {"X-Tenant-ID": str(tenant), "Authorization": "Bearer hm_gw_fixture"}
    session = AsyncMock()
    @asynccontextmanager
    async def transaction(scope):
        assert scope == tenant
        yield session

    app = FastAPI()
    app.include_router(documents.router)
    app.state.hm_store = SimpleNamespace(gateway_by_secret=lambda scope, token:
        SimpleNamespace(tenant_id=tenant, id=gateway) if scope == tenant and token == "hm_gw_fixture" else None)
    monkeypatch.setattr(documents, "transaction", transaction)
    path = "/hypermesh/gateway/router-documents/caller-" + "a" * 64
    body = {"revision": None, "document": {"style": "fixture"}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://plane.test") as client:
        assert (await client.put(path, headers=headers | {"X-Tenant-ID": str(uuid4())}, json=body)).status_code == 401
        session.scalar.side_effect = [None, 0]
        result = await client.put(path, headers=headers, json=body)
        assert result.status_code == 200
        assert result.headers["cache-control"] == "no-store"
        assert session.execute.await_args.args[1]["gateway"] == gateway
        session.scalar.side_effect = [uuid4()]
        assert (await client.put(path, headers=headers, json=body)).status_code == 409
        session.scalar.side_effect = [None, documents.MAX_CALLERS]
        assert (await client.put(path, headers=headers, json=body)).status_code == 429
        body["document"] = {"text": "x" * (1024 * 1024)}
        assert (await client.put(path, headers=headers, json=body)).status_code == 413


async def test_expiry_sweep_continues_past_one_failed_tenant(monkeypatch):
    failed, healthy = uuid4(), uuid4()
    stop = asyncio.Event()
    session = AsyncMock()

    @asynccontextmanager
    async def transaction(scope):
        if scope == failed:
            raise RuntimeError("injected database failure")
        assert scope == healthy
        yield session
        stop.set()

    monkeypatch.setattr(documents, "transaction", transaction)
    store = SimpleNamespace(known_tenant_ids=lambda: [failed, healthy])
    await asyncio.wait_for(documents.purge_expired_sessions(store, stop, lambda: False), timeout=2)
    query, params = session.execute.await_args.args
    assert "expires_at <= now()" in str(query)
    assert params == {"tenant": healthy}


async def test_document_stream_is_bounded_before_parsing(monkeypatch):
    tenant = uuid4()
    app = FastAPI()
    app.include_router(documents.router)
    app.state.hm_store = SimpleNamespace(gateway_by_secret=lambda scope, token:
        SimpleNamespace(tenant_id=tenant, id=uuid4()) if scope == tenant and token == "hm_gw_fixture" else None)
    headers = {"X-Tenant-ID": str(tenant), "Authorization": "Bearer hm_gw_fixture"}
    path = "/hypermesh/gateway/router-documents/caller-" + "a" * 64
    consumed = []

    async def stream():
        consumed.append("first")
        yield b" " * (1024 * 1024 + 65536)
        consumed.append("second")
        yield b"x"
        raise AssertionError("oversized body was consumed further")

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://plane.test") as client:
        assert (await client.put(path, headers=headers | {"Authorization": "Bearer invalid"}, content=stream())).status_code == 401
        assert not consumed
        assert (await client.put(path, headers=headers | {"Content-Length": "3000000"}, content=stream())).status_code == 413
        assert not consumed
        assert (await client.put(path, headers=headers, content=stream())).status_code == 413
        assert consumed == ["first", "second"]
        assert (await client.put(path, headers=headers, content=b"{}")).status_code == 422
