"""Billing creation consults current User scope without cached role authority."""

from datetime import UTC, datetime, timedelta
import json
import uuid
import httpx
import pytest
from fastapi import HTTPException
from hypermesh_service.organization_authority import billing_context
from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt
from starlette.requests import Request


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
        "ambiguous",
        "missing",
        "boolean-version",
    ],
)
async def test_billing_owner_reply_binds_verified_caller(monkeypatch, change):
    tenant = uuid.uuid4()
    organization = uuid.uuid4()
    calls = []
    monkeypatch.setenv("USER_AUTHORITY_URL", "https://user-owner.test")

    def reply(request):
        calls.append(request)
        body = json.loads(request.content)
        assert request.headers["Authorization"] == "Bearer caller-session"
        assert request.headers["X-Tenant-ID"] == str(tenant)
        assert "subject" not in body
        if change == "redirect":
            return httpx.Response(307, headers={"Location": "https://wrong.test"})
        if change == "refused":
            return httpx.Response(403)
        if change == "ambiguous":
            return httpx.Response(409)
        value = {
            **body,
            "subject": "current-subject",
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
            await billing_context("Bearer caller-session", tenant, "current-subject")
        ).organization_id == organization
    else:
        with pytest.raises(HTTPException) as error:
            await billing_context("Bearer caller-session", tenant, "current-subject")
        assert error.value.status_code == (
            {"refused": 403, "ambiguous": 409}.get(change, 503)
        )
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("stale_group", [True, False])
async def test_lease_principal_uses_current_grant_not_old_group(
    monkeypatch, stale_group
):
    from types import SimpleNamespace
    from hypermesh_service import organization_authority
    from hypermesh_service.lease_auth import current_billing_principal

    monkeypatch.setenv("USER_SCOPED_AUTHORITY_REQUIRED", "1")
    tenant = uuid.uuid4()
    user = uuid.uuid4()
    organization = uuid.uuid4()
    sub = str(uuid.uuid4())
    token = mint_tenant_session_jwt(
        claims={"sub": sub},
        tenant_id=tenant,
        extra_roles=["renter"] if stale_group else [],
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/leases",
            "headers": [
                (b"authorization", ("Bearer " + token).encode()),
                (b"x-tenant-id", str(tenant).encode()),
            ],
        }
    )

    async def current(authorization, tid, subject):
        assert authorization == "Bearer " + token and tid == tenant and subject == sub
        return SimpleNamespace(user_id=user,organization_id=organization)

    monkeypatch.setattr(organization_authority, "billing_context", current)
    _, resolved = await current_billing_principal(request, tenant)
    assert resolved == user
    assert request.state.billing_organization_id == organization
    with pytest.raises(HTTPException) as mismatch:
        await current_billing_principal(request, tenant, uuid.uuid4())
    assert mismatch.value.status_code == 403

    async def revoked(*args):
        raise HTTPException(403, "Revoked current membership")

    monkeypatch.setattr(organization_authority, "billing_context", revoked)
    with pytest.raises(HTTPException) as denied:
        await current_billing_principal(request, tenant)
    assert denied.value.status_code == 403


@pytest.mark.asyncio
async def test_existing_lease_ownership_uses_identity_without_billing_membership(
    monkeypatch,
):
    from types import SimpleNamespace
    from hypermesh_service import organization_authority
    from hypermesh_service.internal_auth import (
        require_current_owner_or_internal,
        require_current_lease_close,
    )

    monkeypatch.setenv("USER_SCOPED_AUTHORITY_REQUIRED", "1")
    tenant = uuid.uuid4()
    canonical = uuid.uuid4()
    subject = str(uuid.uuid4())
    token = mint_tenant_session_jwt(claims={"sub": subject}, tenant_id=tenant)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/lease/complete",
            "headers": [
                (b"authorization", ("Bearer " + token).encode()),
                (b"x-tenant-id", str(tenant).encode()),
            ],
        }
    )

    async def identity(authorization, tid, sub):
        assert tid == tenant and sub == subject
        return SimpleNamespace(user_id=canonical)

    async def revoked_billing(*args):
        raise HTTPException(403, "No current billing membership")

    monkeypatch.setattr(organization_authority, "identity_context", identity)
    monkeypatch.setattr(organization_authority, "billing_context", revoked_billing)
    await require_current_owner_or_internal(
        request, tenant_id=tenant, renter_user_id=canonical
    )
    assert (
        await require_current_lease_close(
            request, tenant_id=tenant, renter_user_id=canonical, offered=True
        )
        is False
    )
    with pytest.raises(HTTPException) as wrong:
        await require_current_owner_or_internal(
            request, tenant_id=tenant, renter_user_id=uuid.uuid4()
        )
    assert wrong.value.status_code == 403
    with pytest.raises(HTTPException) as paid:
        await require_current_lease_close(
            request, tenant_id=tenant, renter_user_id=canonical, offered=False
        )
    assert paid.value.status_code == 403


@pytest.mark.asyncio
async def test_renew_checks_current_billing_before_any_lease_change(monkeypatch):
    from types import SimpleNamespace
    from hypermesh_service.interfaces.api import routes

    monkeypatch.setenv("USER_SCOPED_AUTHORITY_REQUIRED", "1")
    tenant = uuid.uuid4()
    canonical = uuid.uuid4()
    lease = SimpleNamespace(renter_user_id=canonical, private_model=None)
    events = []
    token = mint_tenant_session_jwt(claims={"sub": str(canonical)}, tenant_id=tenant)
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/renew",
            "headers": [(b"authorization", ("Bearer " + token).encode())],
        }
    )
    store = SimpleNamespace(
        reload_host_eligibility=lambda *a, **k: events.append("reload")
    )
    monkeypatch.setattr(routes, "require_tenant_id", lambda request: tenant)
    monkeypatch.setattr(routes, "_store", lambda request: store)
    monkeypatch.setattr(routes, "_lease_or_404", lambda *a: lease)

    async def owner(*a, **kw):
        events.append("owner")

    async def denied(*a, **kw):
        events.append("billing")
        raise HTTPException(403, "Membership revoked")

    monkeypatch.setattr(routes, "require_current_owner_or_internal", owner)
    monkeypatch.setattr(routes, "current_billing_principal", denied)
    with pytest.raises(HTTPException) as error:
        await routes.renew_lease_window(
            request, uuid.uuid4(), SimpleNamespace(reserved_hours=2)
        )
    assert error.value.status_code == 403 and events == ["owner", "billing"]
