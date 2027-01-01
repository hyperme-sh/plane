"""Accounting serialization and independent callback routing."""

import asyncio
from types import SimpleNamespace

import pytest
from starlette.requests import Request
from starlette.responses import Response

from hypermesh_service import middleware
from hypermesh_service.accounting import LeaseAccounting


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
async def test_user_ban_callback_can_finish_without_database_checkout(monkeypatch, callback_headers):
    app = SimpleNamespace(state=SimpleNamespace())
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

    async with asyncio.timeout(5):
        first = asyncio.create_task(dispatch())
        await asyncio.wait_for(entered.wait(), 1)
        second = asyncio.create_task(dispatch())
        await asyncio.sleep(0)
        assert calls == [path]
        release.set()
        responses = await asyncio.wait_for(asyncio.gather(first, second), 1)
        assert [response.status_code for response in responses] == [200, 200]
        assert calls == [path, path]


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
