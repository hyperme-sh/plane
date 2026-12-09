"""Software command unit contracts with substituted SQL and authentication."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from hypermesh_service.updates import control as c
from hypermesh_service.interfaces.api import routes


def body(**changes):
    return c.SoftwareRequest(**(dict(request_id=uuid.uuid4(), action="update",
        expected_sha256="a"*64, target_sha256="b"*64,
        expires_at=datetime.now(UTC)+timedelta(hours=1)) | changes))


def row(request, device, tenant):
    return SimpleNamespace(id=request.request_id, device_id=device, tenant_id=tenant,
        action=request.action, expected_sha256=request.expected_sha256,
        target_sha256=request.target_sha256, expires_at=request.expires_at,
        status="pending", running_sha256=None, reason=None)


@pytest.fixture
def boundary(monkeypatch):
    tenant, device = uuid.uuid4(), uuid.uuid4()
    host = SimpleNamespace(id=device, tenant_id=tenant, enrolled=True, archived_at=None, host_org_id=uuid.uuid4())
    def require(org):
        if org != host.host_org_id:
            raise HTTPException(403, "Wrong host organization")
    writer = SimpleNamespace(require=require)
    owner = AsyncMock(return_value=(tenant, writer, host))
    auth = AsyncMock(return_value=host)
    session = SimpleNamespace(scalar=AsyncMock(), flush=AsyncMock(), add=lambda obj: None)
    @asynccontextmanager
    async def transaction(tid, *, write):
        assert tid == tenant
        yield session
    monkeypatch.setattr(c, "identity_session", transaction)
    monkeypatch.setattr(c, "require_device_owner", owner)
    monkeypatch.setattr(routes, "_store", lambda request: object())
    monkeypatch.setattr(routes, "_require_device_auth", auth)
    return tenant, host, owner, auth, session


@pytest.mark.parametrize("changes", [
    {"action":"shell"}, {"target_sha256":"https://example.invalid/binary"},
    {"target_sha256":"a"*64}, {"expires_at":datetime.now()},
    {"extra":"not accepted"},
])
def test_invalid_requests_are_rejected(changes):
    with pytest.raises(ValidationError):
        body(**changes)


@pytest.mark.asyncio
async def test_owner_request_is_idempotent_and_conflicts_fail(boundary):
    tenant, host, owner, _, session = boundary
    request = body()
    old = row(request, host.id, tenant)
    session.scalar.side_effect = [host, old]
    result = await c.request_software(object(), host.id, request)
    assert result["request_id"] == request.request_id
    assert owner.await_count == 1
    old.target_sha256 = "c"*64
    session.scalar.side_effect = [host, old]
    with pytest.raises(HTTPException) as caught:
        await c.request_software(object(), host.id, request)
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_owner_denial_never_reaches_storage(boundary):
    _, host, owner, _, session = boundary
    owner.side_effect = HTTPException(403, "Not your host")
    with pytest.raises(HTTPException):
        await c.request_software(object(), host.id, body())
    session.scalar.assert_not_awaited()


@pytest.mark.asyncio
async def test_pending_request_is_not_overwritten_even_after_expiry(boundary):
    tenant, host, _, _, session = boundary
    old = row(body(expires_at=datetime.now(UTC)-timedelta(seconds=1)), host.id, tenant)
    session.scalar.side_effect = [host, None, old]
    with pytest.raises(HTTPException) as caught:
        await c.request_software(object(), host.id, body())
    assert caught.value.status_code == 409


@pytest.mark.asyncio
async def test_result_requires_exact_target_and_cannot_change_after_ack(boundary):
    tenant, host, _, auth, session = boundary
    request = body()
    old = row(request, host.id, tenant)
    session.scalar.return_value = old
    result = c.SoftwareResult(device_id=host.id, request_id=request.request_id,
        outcome="applied", running_sha256="c"*64, reason="healthy")
    with pytest.raises(HTTPException) as caught:
        await c.software_result(object(), result)
    assert caught.value.status_code == 409
    result.running_sha256 = request.target_sha256
    saved = await c.software_result(object(), result)
    assert saved["status"] == "applied"
    assert (await c.software_result(object(), result))["status"] == "applied"
    result.outcome, result.reason = "failed", "rolled-back"
    with pytest.raises(HTTPException) as caught:
        await c.software_result(object(), result)
    assert caught.value.status_code == 409
    # Both tenant and device are in the SQL selection, independent of RLS.
    stmt = session.scalar.call_args.args[0]
    params = stmt.compile().params
    assert tenant in params.values() and host.id in params.values()
    assert auth.await_count == 4


@pytest.mark.asyncio
async def test_poll_empty_and_missing_result(boundary):
    _, host, _, _, session = boundary
    session.scalar.return_value = None
    assert (await c.next_software(object(), host.id)).status_code == 204
    with pytest.raises(HTTPException) as caught:
        await c.software_result(object(), c.SoftwareResult(device_id=host.id,
            request_id=uuid.uuid4(), outcome="failed", running_sha256="a"*64, reason="expired"))
    assert caught.value.status_code == 404


@pytest.mark.asyncio
async def test_create_checks_expiry_and_persists_exact_target(boundary):
    tenant, host, _, _, session = boundary
    request = body()
    added = []
    session.add = added.append
    session.scalar.side_effect = [host, None, None]
    result = await c.request_software(object(), host.id, request)
    assert result["target_sha256"] == request.target_sha256
    assert len(added) == 1 and added[0].tenant_id == tenant
    session.scalar.side_effect = [host, None]
    with pytest.raises(HTTPException) as caught:
        await c.request_software(object(), host.id, body(expires_at=datetime.now(UTC)+timedelta(days=2)))
    assert caught.value.status_code == 422


def test_version_announcement_is_additive_and_bounded():
    from hypermesh_service.domain.models import AgentHealth
    assert AgentHealth(build_commit="a"*40).build_number is None
    value = AgentHealth(build_version="0.0.190", build_number=190, build_channel="test")
    assert value.build_number == 190
    for change in ({"build_number":-1}, {"build_channel":"arbitrary"}, {"build_version":"x"*65}):
        with pytest.raises(ValidationError):
            AgentHealth(**change)
