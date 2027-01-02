import json
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest

from hypermesh_service import tenant
from hypermesh_service.interfaces.api import aiuditor_tenancy


PATH = "/api/v1/hypermesh/aiuditor/tenant-authority"
SUBJECT = str(uuid4())


@pytest.fixture
def named_session(monkeypatch, tenant_a):
    claims = {
        "sub": SUBJECT,
        "tenant_id": str(tenant_a),
        "azp": "controlplane-frontend",
    }
    monkeypatch.setattr(
        aiuditor_tenancy,
        "try_decode_tenant_session_jwt",
        lambda token: claims if token == "verified-session" else None,
    )
    monkeypatch.setattr(tenant, "_bound_jwt_claims", lambda token: claims)
    return claims


@pytest.mark.asyncio
async def test_reads_current_owner_facts_without_caching(
    http_client, named_session, monkeypatch, tmp_path
):
    tenant_id = named_session["tenant_id"]
    token_file = tmp_path / "host-authority"
    token_file.write_text("a" * 64)
    monkeypatch.setenv("HOST_IDENTITY_OWNER_URL", "https://user.test")
    monkeypatch.setenv("HOST_IDENTITY_OWNER_TOKEN_FILE", str(token_file))
    monkeypatch.setenv("USER_AUTHORITY_URL", "https://user.test")
    seen = []
    member = {
        "id": str(uuid4()),
        "email": "hidden@example.test",
        "keycloak_sub": SUBJECT,
        "is_active": True,
        "group_ids": [],
        "host_group": False,
    }
    tenant_active = True
    approval_allowed = True

    def user_owner(request):
        body = json.loads(request.content)
        assert request.headers["X-Tenant-ID"] == tenant_id == body["tenant_id"]
        seen.append(body)
        if request.url.path == "/api/v1/internal/host-authority":
            assert request.headers["Authorization"] == "Bearer " + "a" * 64
            fact = {
                "version": 1,
                "request_id": body["request_id"],
                "tenant_id": tenant_id,
                "operation": body["operation"],
                "observed_at": datetime.now(UTC).isoformat(),
            }
            if body["operation"] == "tenant-active":
                return httpx.Response(200, json={**fact, "active": tenant_active})
            assert body["subject"] == SUBJECT
            return httpx.Response(200, json={**fact, "member": member})
        assert request.url.path == "/api/v1/authority/check"
        assert request.headers["Authorization"] == "Bearer verified-session"
        assert body["action"] == "approval.resolve"
        return httpx.Response(
            200,
            json={
                **body,
                "subject": SUBJECT,
                "network": None,
                "organization_id": None,
                "allowed": approval_allowed,
            },
        )

    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **_: async_client(transport=httpx.MockTransport(user_owner))
    )
    headers = {"Authorization": "Bearer verified-session", "X-Tenant-ID": tenant_id}
    response = await http_client.get(PATH, headers=headers)
    assert response.status_code == 200
    assert "no-store" in {directive.strip() for directive in response.headers["Cache-Control"].split(",")}
    assert response.json() == {
        "version": 1,
        "tenant_id": tenant_id,
        "subject": SUBJECT,
        "tenant_active": True,
        "member_active": True,
        "approval_allowed": True,
    }
    assert len(seen) == 3

    approval_allowed = False
    response = await http_client.get(PATH, headers=headers)
    assert response.status_code == 200
    assert response.json()["approval_allowed"] is False
    assert len(seen) == 6

    member["is_active"] = False
    response = await http_client.get(PATH, headers=headers)
    assert response.status_code == 200
    assert response.json()["member_active"] is False
    assert response.json()["approval_allowed"] is False
    assert len(seen) == 8

    member["keycloak_sub"] = str(uuid4())
    assert (await http_client.get(PATH, headers=headers)).status_code == 503
    assert len(seen) == 10

    tenant_active = False
    response = await http_client.get(PATH, headers=headers)
    assert response.status_code == 200
    assert response.json()["tenant_active"] is False
    assert response.json()["member_active"] is False
    assert response.json()["approval_allowed"] is False
    assert len(seen) == 11


@pytest.mark.asyncio
async def test_rejects_unbound_requests_before_owner_lookup(
    http_client, named_session, monkeypatch
):
    async def unexpected_lookup(*args):
        pytest.fail("an unbound request reached the identity owner")

    monkeypatch.setattr(aiuditor_tenancy, "current_tenant_membership", unexpected_lookup)
    assert (await http_client.get(PATH)).status_code == 401
    rejected = await http_client.get(PATH, headers={"Authorization": "Bearer renter-exchange"})
    assert rejected.status_code == 401
    headers = {"Authorization": "Bearer verified-session", "X-Tenant-ID": str(uuid4())}
    assert (await http_client.get(PATH, headers=headers)).status_code == 403

    headers["X-Tenant-ID"] = named_session["tenant_id"]
    named_session["azp"] = "other-client"
    assert (await http_client.get(PATH, headers=headers)).status_code == 403


STATUS_PATH = "/api/v1/hypermesh/aiuditor/tenant-status"


@pytest.mark.asyncio
@pytest.mark.parametrize("service", [True, False])
async def test_status_is_live_and_bound_to_caller(http_client, tenant_a, monkeypatch, service):
    from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
    from conftest import tenant_session_headers
    from hypermesh_service import identity_authority

    headers = tenant_session_headers(tenant_a)
    if service:
        token = mint_api_key_session_jwt(
            key_record_id=uuid4(), tenant_id=tenant_a, scopes=[], purpose="service",
        )
        headers["Authorization"] = "Bearer " + token
    observations = iter([True, False, None])

    async def lookup(tid, operation):
        from types import SimpleNamespace
        assert tid == tenant_a and operation == "tenant-active"
        return SimpleNamespace(active=next(observations))

    monkeypatch.setattr(identity_authority, "_host_lookup", lookup)
    for expected in (True, False, False):
        nonce = str(uuid4())
        reply = await http_client.get(STATUS_PATH, headers=headers, params={"request_id": nonce})
        assert reply.status_code == 200
        assert "no-store" in reply.headers["cache-control"].split(", ")
        assert reply.json() == {
            "version": 1, "tenant_id": str(tenant_a), "request_id": nonce, "tenant_active": expected,
        }
    headers["X-Tenant-ID"] = str(uuid4())
    response = await http_client.get(STATUS_PATH, headers=headers, params={"request_id": str(uuid4())})
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_status_refuses_header_only_or_unavailable_owner(http_client, tenant_headers, monkeypatch):
    params = {"request_id": str(uuid4())}
    header_only = {"X-Tenant-ID": tenant_headers["X-Tenant-ID"]}
    assert (await http_client.get(STATUS_PATH, headers=header_only, params=params)).status_code == 401
    monkeypatch.delenv("HOST_IDENTITY_OWNER_URL", raising=False)
    assert (await http_client.get(STATUS_PATH, headers=tenant_headers, params=params)).status_code == 503


@pytest.mark.asyncio
async def test_internal_status_requires_service_auth_and_rechecks_activity(
    http_client, tenant_a, tenant_headers, monkeypatch
):
    from conftest import internal_settle_headers
    from unittest.mock import AsyncMock

    path = "/api/v1/hypermesh/aiuditor/internal/tenant-status"
    active = AsyncMock(side_effect=[True, False])
    monkeypatch.setattr(aiuditor_tenancy, "current_tenant_activity", active)
    service = internal_settle_headers(tenant_a)
    for invalid in (tenant_headers, {**service, **tenant_headers},
                    {**service, "X-Internal-Token": "invalid"}):
        result = await http_client.get(path, headers=invalid, params={"request_id": str(uuid4())})
        assert result.status_code == 401
    active.assert_not_awaited()
    for expected in (True, False):
        nonce = str(uuid4())
        result = await http_client.get(path, headers=service, params={"request_id": nonce})
        assert result.status_code == 200
        assert result.json() == {
            "version": 1, "tenant_id": str(tenant_a), "request_id": nonce, "tenant_active": expected,
        }
        active.assert_awaited_with(tenant_a)
