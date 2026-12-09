"""Each portal read asks payment; the plane never caches financial authority."""
import uuid
from types import SimpleNamespace
import httpx
import pytest
from api.core.config import settings
from hypermesh_service.interfaces.api.routes import list_payouts
from hypermesh_service import payment_obligations


def request(tenant):
    return SimpleNamespace(headers={'X-Tenant-ID':str(tenant),'X-Internal-Token':'replica-test'},
                           state=SimpleNamespace(tenant_id=tenant))

@pytest.mark.asyncio
async def test_payout_reads_observe_payment_owner_changes(monkeypatch):
    monkeypatch.setattr(settings,'hypermesh_internal_token','replica-test')
    monkeypatch.setattr(settings,'payment_internal_token','payment-test')
    monkeypatch.setenv('HYPERMESH_PAYMENT_PROVIDER_URL','http://payment-owner')
    tenant=uuid.uuid4(); rows=[];calls=[]
    def handle(req):
        assert req.url.path=='/api/v1/payments/internal/obligations'
        assert req.headers['X-Tenant-ID']==str(tenant)
        assert req.headers['X-Internal-Token']=='payment-test'
        calls.append(req)
        return httpx.Response(200,json=rows)
    original_client=httpx.AsyncClient
    monkeypatch.setattr(payment_obligations.httpx,'AsyncClient',lambda **kw:original_client(transport=httpx.MockTransport(handle)))
    async def read():
        return await list_payouts(request(tenant))
    assert await read()==[]
    rows.append({'lease_id':str(uuid.uuid4()),'net_usdc_atoms':880000})
    assert await read()==rows
    rows.clear()
    assert await read()==[]
    assert len(calls)==3

@pytest.mark.asyncio
async def test_payout_read_refuses_unavailable_owner(monkeypatch):
    monkeypatch.setattr(settings,'hypermesh_internal_token','replica-test')
    async def unavailable(tenant):
        raise httpx.ConnectError('payment owner unavailable')
    monkeypatch.setattr(payment_obligations,'read_obligations',unavailable)
    with pytest.raises(httpx.ConnectError):
        await list_payouts(request(uuid.uuid4()))
