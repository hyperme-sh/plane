"""Hosted route contracts use explicit unit payment doubles."""
from copy import deepcopy
import uuid

async def test_usage_route_named_replay_and_legacy_separation(http_client,app,tenant_a,tenant_headers):
    from test_lease_usage import _active_p2, _url
    lease=_active_p2(tenant_a)
    lease=lease.model_copy(update={'contract_id':uuid.uuid4(),'payment_currency':'usd','creation_intent':{
        'state':'confirmed','meters':['token_digest_count'],'meter_terms':{'meters':['token_digest_count'],'per_1k_token_cents':15}}})
    store=app.state.hm_store
    from types import SimpleNamespace
    store.meter_sender=SimpleNamespace(close=lambda:None)
    store.leases_for(tenant_a)[lease.id]=lease
    body={'meter':'token_digest_count','quantity':10,'batch_id':'batch-1'}
    assert (await http_client.post(_url(lease),headers=tenant_headers,json=body)).status_code==401
    from conftest import internal_settle_headers
    tenant_headers=internal_settle_headers(tenant_a)
    assert (await http_client.post(_url(lease),headers=tenant_headers,json=body)).status_code==200
    assert (await http_client.post(_url(lease),headers=tenant_headers,json=body)).status_code==200
    assert (await http_client.post(_url(lease),headers=tenant_headers,json=body|{'quantity':True})).status_code==422
    assert (await http_client.post(_url(lease),headers=tenant_headers,json=body|{'quantity':11})).status_code==409
    assert (await http_client.post(_url(lease),headers=tenant_headers,params={'tokens':10})).status_code==409
    assert len(store._persist.rows['meter_forwards'][str(tenant_a)])==1


async def test_offer_freezes_catalog_price_and_default_off(http_client,app,tenant_headers,monkeypatch):
    from test_p0d_payment_bind import _ready_agx,_lease_body
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID,CATALOG_LLAMA_8B
    _ready_agx(app)
    from hypermesh_service.payment_client import FakePaymentClient
    from conftest import DEFAULT_RENTER_SUB
    app.state.payment_client=FakePaymentClient(currency='usd',actor_sub=DEFAULT_RENTER_SUB)
    body=_lease_body(contract_meters=['wall_time','capacity_block'])
    path='/api/v1/hypermesh/leases'
    first=await http_client.post(path,headers=tenant_headers,json=body)
    assert first.status_code==201,first.text
    store=app.state.hm_store
    identifier=uuid.UUID(first.json()['id'])
    original=deepcopy(store.leases_for(MARKETPLACE_TENANT_ID)[identifier].creation_intent['amount_cents'])
    entry=store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    store.catalog_for(MARKETPLACE_TENANT_ID)[entry.id]=entry.model_copy(update={'loaded_hour_min_cents':99999})
    retry=await http_client.post(path,headers=tenant_headers,json=body)
    assert retry.status_code==201,retry.text
    assert store.leases_for(MARKETPLACE_TENANT_ID)[identifier].creation_intent['amount_cents']==original
