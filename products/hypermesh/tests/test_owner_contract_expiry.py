import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text, select
from sqlalchemy.ext.asyncio import async_sessionmaker
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.persist import dump_for_persist, _lease_from_row, _sql_row
from hypermesh_service.models import HypermeshLease
from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
from hypermesh_service.contract_client import TokenUnsetContractClient
from test_lease_ticket import _offer_and_pay, _activate, _gateway_headers
from conftest import agent_headers, enroll_seed_secret


@pytest.mark.asyncio
async def test_tickets_are_capped_to_acknowledged_owner_expiry(http_client, tenant_headers, contract_client, monkeypatch):
    expiry = datetime.now(UTC) + timedelta(minutes=30)
    monkeypatch.setattr(contract_client, 'take_acknowledged_until', lambda _: expiry)
    lease = await _offer_and_pay(http_client, tenant_headers, renter=uuid.uuid4())
    secret = await enroll_seed_secret(http_client, tenant_headers)
    await _activate(http_client, tenant_headers, lease['id'], agent_headers(tenant_headers, secret))
    headers, _ = await _gateway_headers(http_client, tenant_headers)
    response = await http_client.get('/api/v1/hypermesh/gateway/tickets', headers=headers)
    assert datetime.fromisoformat(response.json()['tickets'][0]['exp']) == expiry


def test_router_without_lifespan_does_not_install_a_fake(monkeypatch):
    from hypermesh_service.interfaces.api.routes import _contract
    monkeypatch.delenv('AIUDITOR_SERVICE_URL', raising=False)
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace()))
    assert isinstance(_contract(request), TokenUnsetContractClient)


@pytest.mark.asyncio
async def test_owner_expiry_survives_postgres_reload(async_engine):
    tenant = uuid.uuid4()
    expiry = datetime.now(UTC) + timedelta(minutes=30)
    lease = Lease(id=uuid.uuid4(), tenant_id=tenant, kind=LeaseKind.P1_HARDWARE,
        status=LeaseStatus.OFFERED, renter_user_id=uuid.uuid4(), class_id='test', reserved_hours=720,
        created_at=datetime.now(UTC), contract_id=uuid.uuid4(), contract_until=expiry)
    maker = async_sessionmaker(async_engine, expire_on_commit=False)
    async with maker() as session:
        await session.execute(text('INSERT INTO tenants(id,name,is_active) VALUES(:id,:name,true)'), {'id':tenant,'name':str(tenant)})
        data = _sql_row('leases', dump_for_persist(lease))
        data['created_at'] = lease.created_at
        session.add(HypermeshLease(**data))
        await session.commit()
    async with maker() as session:
        row = await session.scalar(select(HypermeshLease).where(HypermeshLease.id==lease.id))
        restored = _lease_from_row({c.key:getattr(row,c.key) for c in row.__table__.columns})
        assert restored.contract_until == expiry
        assert 'contract_until' not in restored.model_dump(mode='json')


@pytest.mark.asyncio
async def test_expired_ack_never_commits_an_offer(http_client, tenant_headers, contract_client, monkeypatch):
    monkeypatch.setattr(contract_client, 'take_acknowledged_until', lambda _: datetime.now(UTC) - timedelta(seconds=1))
    response = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()), 'kind':'p2_loaded_model', 'catalog_id':'llama-3.1-8b-q4', 'reserved_hours':720})
    assert response.status_code == 503, response.text
    listed = await http_client.get('/api/v1/hypermesh/leases', headers=tenant_headers)
    assert len(listed.json()) == 1
    assert listed.json()[0]["status"] == "offered"
    assert "creation_intent" not in listed.json()[0]


@pytest.mark.asyncio
async def test_missing_client_fails_before_payment_when_called_directly(app, http_client, monkeypatch):
    from hypermesh_service.leases import create_offered_lease
    from hypermesh_service.domain.models import LeaseCreate
    from hypermesh_service.payment_client import FakePaymentClient
    from hypermesh_service.store import new_seeded_store
    from fastapi import HTTPException
    from conftest import _install_placeholder_lab_fixture
    store = app.state.hm_store
    from conftest import allow_p2_checkout
    allow_p2_checkout(store)
    monkeypatch.delenv('AIUDITOR_SERVICE_URL', raising=False)
    payment = FakePaymentClient()
    with pytest.raises(HTTPException) as refused:
        await create_offered_lease(store, payment, tenant_id=MARKETPLACE_TENANT_ID,
            body=LeaseCreate(request_id=uuid.uuid4(), kind='p2_loaded_model', catalog_id='llama-3.1-8b-q4'),
            renter_user_id=uuid.uuid4(), authorization='Bearer test')
    assert refused.value.status_code == 503
    assert not payment.calls


@pytest.mark.asyncio
async def test_checkout_principal_uses_authoritative_service_user_mapping(http_client):
    from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
    from hypermesh_service.service_user_map import bind_service_user, clear_service_user_map
    key, renter = uuid.uuid4(), uuid.uuid4()
    bind_service_user(key, renter)
    try:
        token = mint_api_key_session_jwt(key_record_id=key, tenant_id=MARKETPLACE_TENANT_ID, scopes=[], purpose='service')
        response = await http_client.get('/api/v1/hypermesh/checkout-principal',
            headers={'X-Tenant-ID':str(MARKETPLACE_TENANT_ID), 'Authorization':f'Bearer {token}'})
        assert response.status_code == 200, response.text
        assert response.json()['renter_user_id'] == str(renter)
    finally:
        clear_service_user_map()


@pytest.mark.asyncio
async def test_readiness_without_lifespan_resolves_missing_owner_credential(monkeypatch):
    import httpx
    from hypermesh_service.app import create_app
    monkeypatch.setenv('AIUDITOR_SERVICE_URL', 'http://owner.test')
    monkeypatch.delenv('AIUDITOR_INTERNAL_TOKEN', raising=False)
    app = create_app(enable_db_middleware=False)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://test') as client:
        response = await client.get('/api/v1/hypermesh/ready')
    assert response.status_code == 200
    assert response.json()['contract_client'] == 'aiuditor_token_unset'
    assert isinstance(app.state.contract_client, TokenUnsetContractClient)


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', [False, True])
async def test_paid_unstarted_expired_authority_is_settled_as_failure(http_client, app, tenant_headers, payment_client, missing):
    from hypermesh_service.leases import maybe_activate_lease
    lease = await _offer_and_pay(http_client, tenant_headers, renter=uuid.uuid4())
    store = app.state.hm_store
    saved = store.leases_for(MARKETPLACE_TENANT_ID)[uuid.UUID(lease['id'])]
    store.leases_for(MARKETPLACE_TENANT_ID)[saved.id] = saved.model_copy(update={
        'contract_until':None if missing else datetime.now(UTC)-timedelta(seconds=1)})
    failed = await maybe_activate_lease(store, MARKETPLACE_TENANT_ID, saved.id, payment=payment_client)
    assert failed.status is LeaseStatus.FAILED
    assert failed.activated_at is None
    assert failed.id not in store.tickets_for(MARKETPLACE_TENANT_ID)
    assert len(payment_client.uncharges) == 1
    assert payment_client.uncharges[0]['billing_record_id'] == saved.billing_record_id
    assert payment_client.uncharges[0]['failed_at'] == failed.failed_at
    await maybe_activate_lease(store, MARKETPLACE_TENANT_ID, saved.id, payment=payment_client)
    assert len(payment_client.uncharges) == 1


@pytest.mark.asyncio
async def test_expired_activation_settlement_retries_the_recorded_failure(http_client, app, tenant_headers, payment_client, monkeypatch):
    from hypermesh_service.leases import maybe_activate_lease
    from fastapi import HTTPException
    from unittest.mock import AsyncMock
    lease = await _offer_and_pay(http_client, tenant_headers, renter=uuid.uuid4())
    store = app.state.hm_store
    saved = store.leases_for(MARKETPLACE_TENANT_ID)[uuid.UUID(lease['id'])]
    store.leases_for(MARKETPLACE_TENANT_ID)[saved.id] = saved.model_copy(update={'contract_until':None})
    settlement = AsyncMock(side_effect=[HTTPException(503, 'unavailable'), None])
    monkeypatch.setattr(payment_client, 'uncharge_undelivered', settlement)
    with pytest.raises(HTTPException):
        await maybe_activate_lease(store, MARKETPLACE_TENANT_ID, saved.id, payment=payment_client)
    pending = store.leases_for(MARKETPLACE_TENANT_ID)[saved.id]
    assert pending.failed_at is not None and pending.ended_at is None
    assert any(job.kind.value == 'lease_stop' and job.lease_id == saved.id for job in store.jobs_for(MARKETPLACE_TENANT_ID).values())
    failed = await maybe_activate_lease(store, MARKETPLACE_TENANT_ID, saved.id, payment=payment_client)
    assert failed.status is LeaseStatus.FAILED
    assert settlement.call_args_list[0].kwargs['failed_at'] == settlement.call_args_list[1].kwargs['failed_at']


@pytest.mark.asyncio
@pytest.mark.parametrize('seconds,allowed', [(-1, False), (None, False), (3600, True)])
async def test_sql_activation_claim_requires_live_deadline(migrated_postgres, seconds, allowed):
    from sqlalchemy import create_engine
    from hypermesh_service.persist import SqlPersistSession
    tenant, lease_id = uuid.uuid4(), uuid.uuid4()
    engine = create_engine(migrated_postgres)
    with engine.begin() as connection:
        connection.execute(text('INSERT INTO tenants(id,name,is_active) VALUES(:id,:name,true)'), {'id':tenant,'name':str(tenant)})
        connection.execute(text('''INSERT INTO hypermesh_leases(id,tenant_id,kind,status,renter_user_id,class_id,reserved_hours,created_at,contract_id,contract_until,token_count,loaded_hours,purpose)
            VALUES(:id,:tenant,'p1_hardware','starting',:renter,'test',1,now(),:contract,:expiry,0,0,'renter')'''),
            {'id':lease_id,'tenant':tenant,'renter':uuid.uuid4(),'contract':uuid.uuid4(),
             'expiry':None if seconds is None else datetime.now(UTC)+timedelta(seconds=seconds)})
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        assert persist.compare_and_set_lease(tenant, lease_id, expect_status='starting', status='active', contract_live=True) is allowed
        with engine.connect() as connection:
            assert connection.scalar(text('SELECT status FROM hypermesh_leases WHERE id=:id'), {'id':lease_id}) == ('active' if allowed else 'starting')
    finally:
        persist._engine.dispose()
        engine.dispose()
