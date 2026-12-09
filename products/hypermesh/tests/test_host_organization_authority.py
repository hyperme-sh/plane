"""HTTPS owner facts bind nonce, scope, subject and freshness; no fallback."""

from datetime import UTC, datetime, timedelta
import json
import uuid
import httpx
import pytest
from fastapi import HTTPException
from hypermesh_service.host_organization_authority import resolve


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "none",
        "nonce",
        "tenant",
        "subject",
        "stale",
        "redirect",
        "refused",
        "missing",
        "boolean-version",
    ],
)
async def test_owner_response_is_current_and_exact(tmp_path, monkeypatch, change):
    tenant = uuid.uuid4()
    organization = uuid.uuid4()
    key = tmp_path / "purpose"
    key.write_text("a" * 64)
    monkeypatch.setenv("HOST_IDENTITY_OWNER_URL", "https://user-owner.test")
    monkeypatch.setenv("HOST_IDENTITY_OWNER_TOKEN_FILE", str(key))
    calls = []

    def reply(request):
        calls.append(request)
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer " + "a" * 64
        assert request.headers["X-Tenant-ID"] == str(tenant)
        if change == "redirect":
            return httpx.Response(307, headers={"Location": "https://wrong.test"})
        if change == "refused":
            return httpx.Response(403)
        value = {
            **body,
            "user_id": str(uuid.uuid4()),
            "organization_id": str(organization),
            "observed_at": datetime.now(UTC).isoformat(),
        }
        if change == "nonce":
            value["request_id"] = str(uuid.uuid4())
        if change == "tenant":
            value["tenant_id"] = str(uuid.uuid4())
        if change == "subject":
            value["subject"] = "wrong"
        if change == "stale":
            value["observed_at"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()
        if change == "missing":
            value.pop("organization_id")
        if change == "boolean-version":
            value["version"] = True
        return httpx.Response(200, json=value)

    original = httpx.AsyncClient

    def client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        kwargs["transport"] = httpx.MockTransport(reply)
        return original(**kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    if change == "none":
        assert (
            await resolve(tenant, "canonical-owner")
        ).organization_id == organization
    else:
        with pytest.raises(HTTPException) as error:
            await resolve(tenant, "canonical-owner")
        assert error.value.status_code == (403 if change == "refused" else 503)
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_missing_or_cleartext_owner_is_not_a_legacy_fallback(monkeypatch):
    for origin in ["", "http://user-owner.test", "https://user-owner.test/path"]:
        monkeypatch.setenv("HOST_IDENTITY_OWNER_URL", origin)
        with pytest.raises(HTTPException) as error:
            await resolve(uuid.uuid4(), "owner")
        assert error.value.status_code == 503
