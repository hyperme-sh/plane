"""Unit checks for the Plane PostgreSQL connection budget."""

import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import TimeoutError
from sqlalchemy.pool import QueuePool
from starlette.requests import Request
from starlette.responses import Response

from hypermesh_service import database_budget as budget
from hypermesh_service import middleware
from hypermesh_service.accounting import LeaseAccounting
from hypermesh_service.persist import SqlPersistSession


@pytest.mark.parametrize("raw", ["0", "-2", "3.5", " 10", "", "abc", "９", "1000000000"])
def test_invalid_database_budget_refuses_before_the_server_starts(monkeypatch, raw):
    monkeypatch.setenv(budget.CONNECTION_BUDGET_ENV, raw)
    with pytest.raises(ValueError, match="must be a positive integer"):
        budget.connection_budget(billing=True)


def test_database_budget_reserves_direct_and_optional_connections(monkeypatch):
    monkeypatch.delenv("METRICS_OUTBOX_PROBE", raising=False)
    monkeypatch.delenv("HYPERMESH_SHARED_CAPACITY_DSN", raising=False)
    monkeypatch.setenv(budget.CONNECTION_BUDGET_ENV, "9")
    minimum = budget.connection_budget(billing=False)
    assert (minimum.primary, minimum.http, minimum.http_requests) == (3, 2, 1)
    with pytest.raises(ValueError, match="at least 10"):
        budget.connection_budget(billing=True)
    monkeypatch.setenv("METRICS_OUTBOX_PROBE", "1")
    monkeypatch.setenv("HYPERMESH_SHARED_CAPACITY_DSN", "separately bound")
    with pytest.raises(ValueError, match="at least 12"):
        budget.connection_budget(billing=True)
    monkeypatch.setenv(budget.CONNECTION_BUDGET_ENV, "16")
    larger = budget.connection_budget(billing=True)
    assert (larger.primary, larger.http, larger.http_requests) == (5, 4, 2)


def test_production_does_not_assume_a_connection_budget(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    monkeypatch.delenv(budget.CONNECTION_BUDGET_ENV, raising=False)
    with pytest.raises(ValueError, match="required for production"):
        budget.connection_budget(billing=True)


def test_primary_engine_uses_the_selected_pool_size():
    persist = SqlPersistSession.from_url("postgresql://plane@localhost/plane", pool_size=2)
    try:
        assert persist.engine.pool.size() == 2
        assert persist.engine.pool._max_overflow == 0
    finally:
        persist.dispose()


def test_pool_refuses_overflow_while_slots_are_checked_out():
    def fake_connection():
        return SimpleNamespace(rollback=lambda: None, close=lambda: None)

    pool = QueuePool(fake_connection, pool_size=budget.MIN_PRIMARY_CONNECTIONS, max_overflow=0, timeout=0)
    first, second, owner_query = (pool.connect() for _ in range(3))
    try:
        with pytest.raises(TimeoutError):
            pool.connect()
        first.close()
        pool.connect().close()
    finally:
        first.close()
        second.close()
        owner_query.close()
        pool.dispose()


@pytest.mark.asyncio
async def test_http_admission_preserves_the_nested_handler_connection(monkeypatch):
    app = SimpleNamespace(state=SimpleNamespace(db_admission=asyncio.BoundedSemaphore(1)))
    connections = asyncio.BoundedSemaphore(2)
    started = asyncio.Event()
    release = asyncio.Event()
    entered = []

    @asynccontextmanager
    async def session():
        async with connections:
            yield object()

    async def set_tenant(*_args):
        pass

    monkeypatch.setattr(middleware, "get_session_maker", lambda: session)
    monkeypatch.setattr(middleware, "set_current_tenant_id_guc", set_tenant)
    monkeypatch.setattr(middleware, "rls_tenant_id", lambda _request: None)
    middleware_instance = middleware.HypermeshServiceDbMiddleware(lambda *_args: None)

    async def handler(request):
        async with session():
            entered.append(request.url.path)
            if request.url.path == "/first":
                started.set()
                await release.wait()
            return Response()

    def request(path):
        return Request({"type": "http", "method": "GET", "path": path, "headers": [], "app": app})

    first = asyncio.create_task(middleware_instance.dispatch(request("/first"), handler))
    await asyncio.wait_for(started.wait(), timeout=1)
    second = asyncio.create_task(middleware_instance.dispatch(request("/second"), handler))
    await asyncio.sleep(0)
    assert entered == ["/first"]
    release.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
    assert entered == ["/first", "/second"]


@pytest.mark.asyncio
async def test_accounting_connections_wait_and_release_after_failure():
    opened, peak = 0, 0
    release = asyncio.Event()
    first_opened = asyncio.Event()

    async def transaction(*, fail=False):
        nonlocal opened, peak
        opened += 1
        peak = max(peak, opened)
        try:
            if fail:
                first_opened.set()
                await release.wait()
                raise RuntimeError("simulated failure")
            assert release.is_set()
        finally:
            opened -= 1

    owner = LeaseAccounting(SimpleNamespace(transaction=transaction), mode="internal")

    async def first():
        with pytest.raises(RuntimeError, match="simulated failure"):
            await owner._call(owner.backend.transaction, fail=True)

    first_task = asyncio.create_task(first())
    await asyncio.wait_for(first_opened.wait(), timeout=1)
    second_task = asyncio.create_task(owner._call(owner.backend.transaction))
    await asyncio.sleep(0)
    assert not second_task.done()
    release.set()
    await asyncio.wait_for(asyncio.gather(first_task, second_task), timeout=1)
    assert (peak, opened) == (1, 0)


@pytest.fixture
def callback_headers(monkeypatch):
    monkeypatch.setenv(middleware.BANS, "fixture-ban-read")
    return [(b"authorization", b"Bearer fixture-ban-read")]


@pytest.mark.asyncio
async def test_user_ban_callback_can_finish_while_host_owns_only_http_slot(monkeypatch, callback_headers):
    admission = asyncio.BoundedSemaphore(1)
    app = SimpleNamespace(state=SimpleNamespace(db_admission=admission))
    path = "/api/v1/hypermesh/internal/user/active-ban"
    instance = middleware.HypermeshServiceDbMiddleware(lambda *_args: None)
    monkeypatch.setattr(middleware, "get_session_maker", lambda: pytest.fail("unused HTTP checkout"))
    monkeypatch.setattr(middleware, "rls_tenant_id", lambda req: "bound")
    entered = asyncio.Event()
    release = asyncio.Event()
    calls = []

    async def read(request):
        assert request.state.tenant_id == "bound"
        calls.append(request.url.path)
        entered.set()
        await release.wait()
        return Response(status_code=200)

    def dispatch(target=path):
        request = Request({"type": "http", "method": "POST", "path": target, "headers": callback_headers, "app": app})
        return instance.dispatch(request, read)

    async with admission:
        first = asyncio.create_task(dispatch())
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(dispatch())
        ordinary = asyncio.create_task(dispatch(path + "-other"))
        try:
            await asyncio.sleep(0)
            assert calls == [path]
            release.set()
            responses = await asyncio.wait_for(asyncio.gather(first, second), 1)
            assert [response.status_code for response in responses] == [200, 200]
            assert calls == [path, path]
            assert not ordinary.done()
        finally:
            ordinary.cancel()
            await asyncio.gather(ordinary, return_exceptions=True)


@pytest.mark.asyncio
async def test_ban_callback_rejects_tenant_error_and_releases_permit(monkeypatch, callback_headers):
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
async def test_ban_callback_checks_service_credential_before_admission(callback_headers):
    instance = middleware.HypermeshServiceDbMiddleware(lambda *_args: None)
    async with instance._ban_admission:
        for headers in ([], [(b"authorization", b"Bearer unrelated")], callback_headers * 2):
            request = Request({"type": "http", "method": "POST", "headers": headers,
                               "path": "/api/v1/hypermesh/internal/user/active-ban"})
            response = await asyncio.wait_for(
                instance.dispatch(request, lambda _: pytest.fail("unexpected read")), 1
            )
            assert response.status_code == 403


@pytest.mark.asyncio
async def test_discovery_preserves_tenant_while_database_is_busy(monkeypatch):
    admission = asyncio.BoundedSemaphore(1)
    app = SimpleNamespace(state=SimpleNamespace(db_admission=admission))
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

    async with admission:
        monkeypatch.setattr(middleware, "rls_tenant_id", reject)
        assert (await asyncio.wait_for(dispatch(), 1)).status_code == 403
        monkeypatch.setattr(middleware, "rls_tenant_id", lambda request: "bound")
        assert (await asyncio.wait_for(dispatch(), 1)).status_code == 200
        for method, target in (("POST", path), ("GET", path + "-other")):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(dispatch(method, target), 0.05)
