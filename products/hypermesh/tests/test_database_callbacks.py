"""Independent accounting scopes and independent callback routing."""

import asyncio
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response

from hypermesh_service import middleware
from hypermesh_service.accounting import LeaseAccounting


@pytest.mark.asyncio
async def test_independent_accounting_scopes_run_concurrently():
    barrier = asyncio.Barrier(2)

    async def entitlement(scope, resource):
        await barrier.wait()
        return resource

    owner = LeaseAccounting(SimpleNamespace(entitlement=entitlement), mode="internal")
    leases = [SimpleNamespace(id=i, tenant_id=i, renter_user_id=i, accounting_backend="internal")
              for i in (1, 2)]
    async with asyncio.timeout(5):
        results = await asyncio.gather(*(owner.entitlement(lease, None) for lease in leases))
    assert results == ["lease:1", "lease:2"]


@pytest.fixture
def callback_headers(monkeypatch):
    monkeypatch.setenv(middleware.BANS, "fixture-ban-read")
    return [(b"authorization", b"Bearer fixture-ban-read")]


@pytest.mark.asyncio
async def test_user_ban_callback_can_finish_without_database_checkout(monkeypatch, callback_headers):
    app = SimpleNamespace(state=SimpleNamespace())
    path = "/api/v1/hypermesh/internal/user/active-ban"
    instance = middleware.HypermeshServiceDbMiddleware(lambda *_args: None)
    monkeypatch.setattr(middleware, "get_session_maker", lambda: pytest.fail("unused HTTP checkout"))
    monkeypatch.setattr(middleware, "rls_tenant_id", lambda req: "bound")
    barrier = asyncio.Barrier(2)
    calls = []

    async def read(request):
        assert request.state.tenant_id == "bound"
        calls.append(request.url.path)
        await barrier.wait()
        return Response(status_code=200)

    def dispatch(target=path):
        request = Request({"type": "http", "method": "POST", "path": target, "headers": callback_headers, "app": app})
        return instance.dispatch(request, read)

    async with asyncio.timeout(5):
        responses = await asyncio.gather(dispatch(), dispatch())
        assert [response.status_code for response in responses] == [200, 200]
        assert calls == [path, path]


@pytest.mark.asyncio
async def test_ban_callback_rejects_tenant_error(monkeypatch, callback_headers):
    instance = middleware.HypermeshServiceDbMiddleware(lambda *_args: None)
    request = Request({"type": "http", "method": "POST", "headers": callback_headers,
                       "path": "/api/v1/hypermesh/internal/user/active-ban"})

    def reject(_request):
        raise middleware.HTTPException(403, "Tenant mismatch")

    monkeypatch.setattr(middleware, "rls_tenant_id", reject)
    for _ in range(2):
        response = await asyncio.wait_for(instance.dispatch(request, lambda _: pytest.fail("unexpected read")), 1)
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_ban_callback_checks_service_credential_before_read(callback_headers):
    instance = middleware.HypermeshServiceDbMiddleware(lambda *_args: None)
    for headers in ([], [(b"authorization", b"Bearer unrelated")], callback_headers * 2):
        request = Request({"type": "http", "method": "POST", "headers": headers,
                           "path": "/api/v1/hypermesh/internal/user/active-ban"})
        response = await asyncio.wait_for(
            instance.dispatch(request, lambda _: pytest.fail("unexpected read")), 1
        )
        assert response.status_code == 403


@pytest.mark.asyncio
async def test_discovery_preserves_tenant_without_database_checkout(monkeypatch):
    app = SimpleNamespace(state=SimpleNamespace())
    instance = middleware.HypermeshServiceDbMiddleware(lambda *_args: None)
    path = "/api/v1/hypermesh/agent/identity/configuration"
    monkeypatch.setattr(middleware, "get_session_maker", lambda: pytest.fail("unexpected checkout"))

    async def read(request):
        assert request.state.tenant_id == "bound"
        return Response(status_code=200)

    def dispatch(method="GET", target=path):
        request = Request({"type": "http", "method": method, "path": target, "headers": [], "app": app})
        return instance.dispatch(request, read)

    def reject(request):
        raise middleware.HTTPException(403, "tenant mismatch")

    async with asyncio.timeout(5):
        monkeypatch.setattr(middleware, "rls_tenant_id", reject)
        assert (await asyncio.wait_for(dispatch(), 1)).status_code == 403
        monkeypatch.setattr(middleware, "rls_tenant_id", lambda request: "bound")
        assert (await asyncio.wait_for(dispatch(), 1)).status_code == 200


def test_violation_guard_checkout_fails_fast(monkeypatch):
    from unittest.mock import Mock
    import sqlalchemy
    from hypermesh_service.violation_operations import violation_operation

    engine = Mock()
    engine.connect.side_effect = sqlalchemy.exc.TimeoutError()
    factory = Mock(return_value=engine)
    monkeypatch.setattr(sqlalchemy, "create_engine", factory)
    persist = SimpleNamespace(_session_factory=SimpleNamespace(
        kw={"bind": SimpleNamespace(url="postgresql://example/plane")}))
    with pytest.raises(middleware.HTTPException) as error:
        with violation_operation(persist, "tenant", "lease", "operation", "stop", "reason"):
            pytest.fail("unexpected enforcement")
    assert error.value.status_code == 503
    factory.assert_called_once_with("postgresql://example/plane", pool_timeout=0)


@pytest.mark.parametrize("url, separate", [
    ("postgresql+asyncpg://example/plane", True),
    ("sqlite+aiosqlite:///:memory:", False),
])
def test_outer_transaction_leaves_nested_pool_available(url, separate):
    from unittest.mock import patch
    from hypermesh_service.app import _session_engines

    created = []

    def create(target):
        assert target == url
        created.append(object())
        return created[-1]

    with patch("hypermesh_service.app.create_async_engine", create):
        handler, outer = _session_engines(url)
    assert (handler is not outer) == separate
    assert len(created) == (2 if separate else 1)
