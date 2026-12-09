"""Real SDK signing and HTTP routing preserve exact version and purpose boundaries."""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import httpx
from azure.storage.blob import UserDelegationKey
from fastapi import FastAPI, Request
from hypermesh_service.private_models import admission_client as authority
from hypermesh_service.private_models.delivery import signed_url


async def test_read_grant_signs_only_the_sealed_version():
    now = datetime.now(UTC)
    key = UserDelegationKey()
    key.signed_oid, key.signed_tid = str(uuid.uuid4()), str(uuid.uuid4())
    key.signed_start = (now - timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%SZ")
    key.signed_expiry = (now + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    key.signed_service, key.signed_version, key.value = "b", "2025-05-05", "YQ=="
    service = SimpleNamespace(get_user_delegation_key=AsyncMock(return_value=key))
    file = {"blob_path": f"uploads/{uuid.uuid4()}/{uuid.uuid4()}/0000", "version_id": "sealed+version"}
    address = await signed_url(service, "modeltest", file, now + timedelta(minutes=15))
    url = urlsplit(address)
    values = parse_qs(url.query)
    assert url.hostname == "modeltest.blob.core.windows.net"
    assert url.path == "/quarantine/" + file["blob_path"]
    assert values["sr"] == ["bv"] and values["sp"] == ["r"]
    assert values["versionid"] == [file["version_id"]] and values["spr"] == ["https"]
    assert "sig" in values and "comp" not in values


async def test_authority_create_has_no_slash_redirect_and_purpose_headers(monkeypatch):
    app = FastAPI()
    tenant = uuid.uuid4()
    base = "/api/v1/aiuditor/internal/private-model-admissions"
    seen = []

    @app.post(base)
    async def create(request: Request):
        assert request.headers["X-Model-Admission-Token"] == "t" * 32
        assert request.headers["X-Tenant-ID"] == str(tenant)
        seen.append("create")
        return {"status": "sandboxing"}

    @app.get(base + "/scope")
    async def read():
        seen.append("read")
        return {"status": "hold"}

    real = httpx.AsyncClient
    monkeypatch.setattr(authority.httpx, "AsyncClient", lambda **kwargs: real(transport=httpx.ASGITransport(app=app), **kwargs))
    monkeypatch.setenv("HYPERMESH_MODEL_ADMISSION_URL", "https://authority.test" + base)
    monkeypatch.setenv("HYPERMESH_MODEL_ADMISSION_TOKEN", "t" * 32)
    async with authority.admission_client(tenant) as client:
        assert (await authority.accepted(await client.post("", json={}))) == {"status": "sandboxing"}
        assert (await authority.accepted(await client.get("scope"))) == {"status": "hold"}
    assert seen == ["create", "read"]
