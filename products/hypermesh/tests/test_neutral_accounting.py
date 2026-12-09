"""Owner accounting contracts against an explicitly in-memory transaction double."""
import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import uuid

import pytest
from fastapi import HTTPException
from controlplane_accounting import Mutation, Quantity
from controlplane_accounting.backends import InternalBackend
from hypermesh_service.accounting import LeaseAccounting, for_lease
from hypermesh_service.domain.models import Lease, LeaseCreate, LeaseKind, LeaseStatus
from hypermesh_service.leases import create_offered_lease
from hypermesh_service.seed import CATALOG_LLAMA_8B
from hypermesh_ticket import TICKET_PURPOSE_RENTER

pytestmark = pytest.mark.asyncio


class RepositoryDouble:
    def __init__(self):
        self.rows = {}
        self.lock = asyncio.Lock()

    @asynccontextmanager
    async def transaction(self, scope):
        async with self.lock:
            state = deepcopy(self.rows.get(scope, {}))
            yield state
            self.rows[scope] = deepcopy(state)


def lease(**changes):
    values = dict(id=uuid.uuid4(), tenant_id=uuid.uuid4(), renter_user_id=uuid.uuid4(),
                  kind=LeaseKind.P1_HARDWARE, status=LeaseStatus.OFFERED, class_id='unit-test',
                  reserved_hours=1, created_at=datetime.now(UTC),
                  accounting_backend='internal',
                  accounting_quantity={'amount':3600000, 'unit':'milliseconds'})
    values.update(changes)
    return Lease(**values)


async def funded(row=None, *, ttl=32*86400):
    row = row or lease()
    backend = InternalBackend(RepositoryDouble(), authorize=lambda scope, op: True,
                              reservation_ttl=ttl)
    owner = LeaseAccounting(backend, mode='internal')
    await backend.grant(Mutation(owner.scope(row), 'test-grant'),
                        Quantity(row.reserved_hours*3600000, 'milliseconds'))
    binding = await owner.reserve(row)
    return owner, row.model_copy(update=binding)


async def test_partial_delivery_replay_uses_integer_milliseconds():
    owner, row = await funded()
    start = datetime.now(UTC)
    row = row.model_copy(update={'activated_at':start, 'contract_until':start+timedelta(hours=1)})
    stop = start+timedelta(seconds=12, microseconds=345678)
    await owner.finish(row, stopped_at=stop)
    await owner.finish(row, stopped_at=stop)
    balance = await owner.backend.balance(owner.scope(row), 'milliseconds')
    assert (balance.consumed.amount, balance.reserved.amount, balance.available.amount) == (12345, 0, 3587655)
    assert len(await owner.backend.usage(owner.scope(row))) == 1
    with pytest.raises(HTTPException) as error:
        await owner.finish(row, stopped_at=stop+timedelta(seconds=1))
    assert error.value.status_code == 409


async def test_long_offer_replay_preserves_reference_and_expiry():
    owner, row = await funded(lease(reserved_hours=720,
        accounting_quantity={'amount':720*3600000, 'unit':'milliseconds'}))
    binding = await owner.reserve(row)
    assert binding['accounting_ref'] == row.accounting_ref
    assert binding['accounting_expires_at'] == row.accounting_expires_at
    await owner.authorize(row)


async def test_short_reservation_is_released_before_refusal():
    row = lease()
    backend = InternalBackend(RepositoryDouble(), authorize=lambda scope, op: True)
    owner = LeaseAccounting(backend, mode='internal')
    await backend.grant(Mutation(owner.scope(row), 'test-grant'), Quantity(3600000,'milliseconds'))
    with pytest.raises(HTTPException) as error:
        await owner.reserve(row)
    assert error.value.status_code == 410
    balance = await backend.balance(owner.scope(row), 'milliseconds')
    assert balance.reserved.amount == 0
    assert balance.available.amount == 3600000


async def test_uncertain_reservation_can_be_cancelled_repeatedly():
    owner, bound = await funded()
    pending = bound.model_copy(update={'accounting_ref':None, 'accounting_expires_at':None})
    await owner.cancel_pending(pending)
    await owner.cancel_pending(pending)
    balance = await owner.backend.balance(owner.scope(bound), 'milliseconds')
    assert balance.reserved.amount == balance.consumed.amount == 0
    assert balance.available.amount == 3600000


async def test_scope_and_original_backend_are_required():
    owner, row = await funded()
    with pytest.raises(HTTPException) as error:
        await owner.authorize(row.model_copy(update={'tenant_id':uuid.uuid4()}))
    assert error.value.status_code == 403
    with pytest.raises(HTTPException) as error:
        LeaseAccounting(owner.backend, mode='none').bound(row)
    assert error.value.status_code == 503
    with pytest.raises(HTTPException):
        for_lease(object(), row)


async def test_delivered_quantity_cannot_exceed_reserved_window():
    owner, row = await funded()
    start = datetime.now(UTC)
    row = row.model_copy(update={'activated_at':start, 'contract_until':start+timedelta(seconds=2)})
    await owner.finish(row, stopped_at=start+timedelta(hours=2))
    balance = await owner.backend.balance(owner.scope(row), 'milliseconds')
    assert balance.consumed.amount == 2000


async def test_legacy_paid_document_remains_readable():
    row = lease(status=LeaseStatus.PAID, accounting_backend=None, accounting_quantity=None,
                billing_record_id=uuid.uuid4())
    assert row.model_dump(mode='json')['status'] == 'paid'
    assert row.funding_state == 'funded'
    assert for_lease(object(), row) is None


@pytest.mark.parametrize('lose_response', [False, True])
async def test_owner_offer_replay_and_changed_request(http_client, app, tenant_headers, tenant_a, monkeypatch, lose_response):
    from conftest import CATALOG_LLAMA_8B, DEFAULT_RENTER_SUB
    from controlplane_accounting import Scope
    backend = InternalBackend(RepositoryDouble(), authorize=lambda scope, op: True,
                              reservation_ttl=32*86400)
    app.state.hm_store.accounting = LeaseAccounting(backend, mode='internal')
    scope = Scope(str(tenant_a), DEFAULT_RENTER_SUB)
    await backend.grant(Mutation(scope, 'fixture-grant'), Quantity(3600000, 'milliseconds'))
    body = {'request_id':str(uuid.uuid4()), 'kind':'p2_loaded_model',
            'catalog_id':CATALOG_LLAMA_8B, 'renter_user_id':DEFAULT_RENTER_SUB, 'reserved_hours':1}
    if lose_response:
        from controlplane_accounting import AccountingError
        reserve = backend.reserve
        lost = False
        async def uncertain(*args):
            nonlocal lost
            result = await reserve(*args)
            if not lost:
                lost = True
                raise AccountingError('unavailable')
            return result
        monkeypatch.setattr(backend, 'reserve', uncertain)
        failed = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
        assert failed.status_code == 503, failed.text
    first = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert first.status_code == 201, first.text
    assert first.json()['funding_state'] == 'funded'
    assert first.json()['status'] in ('paid','starting')
    assert first.json()['billing_record_id'] is None
    assert first.json()['accounting_quantity'] == {'amount':3600000, 'unit':'milliseconds'}
    replay = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers, json=body)
    assert replay.status_code == 201, replay.text
    assert replay.json()['accounting_ref'] == first.json()['accounting_ref']
    conflict = await http_client.post('/api/v1/hypermesh/leases', headers=tenant_headers,
                                     json=body | {'reserved_hours':2})
    assert conflict.status_code == 409
    assert (await backend.balance(scope,'milliseconds')).reserved.amount == 3600000


async def test_neutral_lease_cannot_renew_without_new_allocation():
    from hypermesh_service.store import HypermeshStore
    from hypermesh_service.leases import renew_lease
    owner, row = await funded()
    store = HypermeshStore()
    row = row.model_copy(update={'status':LeaseStatus.ACTIVE})
    store.leases_for(row.tenant_id)[row.id] = row
    with pytest.raises(HTTPException) as error:
        renew_lease(store, row.tenant_id, row.id, reserved_hours=1)
    assert error.value.status_code == 409
    assert store.leases_for(row.tenant_id)[row.id].reserved_hours == 1


async def test_refused_short_window_can_still_be_cancelled():
    row = lease()
    backend = InternalBackend(RepositoryDouble(), authorize=lambda scope, op: True)
    owner = LeaseAccounting(backend, mode='internal')
    await backend.grant(Mutation(owner.scope(row),'test-grant'),Quantity(3600000,'milliseconds'))
    with pytest.raises(HTTPException):
        await owner.reserve(row)
    await owner.cancel_pending(row)
    assert (await backend.balance(owner.scope(row),'milliseconds')).reserved.amount == 0


async def test_pending_cancel_retries_after_backend_outage(http_client, app, tenant_headers, tenant_a, monkeypatch):
    from conftest import DEFAULT_RENTER_SUB
    from controlplane_accounting import AccountingError
    owner, bound = await funded(lease(tenant_id=tenant_a, renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB)))
    pending = bound.model_copy(update={'accounting_ref':None,'accounting_expires_at':None})
    app.state.hm_store.accounting = owner
    app.state.hm_store.leases_for(tenant_a)[pending.id] = pending
    original = owner.cancel_pending
    async def unavailable(row):
        raise HTTPException(503,'Accounting unavailable')
    monkeypatch.setattr(owner,'cancel_pending',unavailable)
    url = f'/api/v1/hypermesh/leases/{pending.id}/close'
    failed = await http_client.post(url, headers=tenant_headers)
    assert failed.status_code == 503
    assert app.state.hm_store.leases_for(tenant_a)[pending.id].ended_at is None
    monkeypatch.setattr(owner,'cancel_pending',original)
    retried = await http_client.post(url, headers=tenant_headers)
    assert retried.status_code == 200, retried.text
    assert retried.json()['ended_at'] is not None
    assert (await owner.backend.balance(owner.scope(bound),'milliseconds')).reserved.amount == 0


async def test_entitlement_expiry_is_independent_of_reservation(monkeypatch):
    from dataclasses import replace
    owner, row = await funded()
    entitlement = await owner.backend.entitlement(owner.scope(row), owner.resource(row))
    async def expired(*args): return replace(entitlement, allowed=True, expires_at=0)
    monkeypatch.setattr(owner.backend, 'entitlement', expired)
    with pytest.raises(HTTPException) as denied: await owner.authorize(row)
    assert denied.value.status_code == 403


@pytest.mark.parametrize('status', ['pending', 'refused'])
async def test_unaccepted_settlement_keeps_close_retryable(monkeypatch, status):
    from controlplane_accounting import Settlement
    owner, row = await funded()
    async def unsettled(mutation, period):
        return Settlement(mutation.scope, 'pending-settlement', period, status)
    from dataclasses import replace
    capabilities = await owner.backend.capabilities(owner.scope(row))
    async def supports_settle(*args): return replace(capabilities, operations=capabilities.operations + ('settle',))
    monkeypatch.setattr(owner.backend, 'capabilities', supports_settle)
    monkeypatch.setattr(owner.backend, 'settle', unsettled)
    with pytest.raises(HTTPException) as denied:
        await owner.finish(row, stopped_at=row.created_at)
    assert denied.value.status_code == 503


async def test_failure_recovers_pending_reservation_before_terminal_state(monkeypatch):
    from types import SimpleNamespace
    from hypermesh_service.leases import uncharge_undelivered_remainder
    owner, bound = await funded()
    pending = bound.model_copy(update={'accounting_ref':None, 'accounting_expires_at':None})
    await uncharge_undelivered_remainder(SimpleNamespace(accounting=owner), pending, None)
    balance = await owner.backend.balance(owner.scope(bound), 'milliseconds')
    assert balance.reserved.amount == 0 and balance.consumed.amount == 0


async def test_definitive_quota_denial_releases_host_claim(http_client,app,tenant_headers,tenant_a):
    from conftest import CATALOG_LLAMA_8B,DEFAULT_RENTER_SUB
    from controlplane_accounting import Scope
    backend=InternalBackend(RepositoryDouble(),authorize=lambda s,o:True,reservation_ttl=32*86400)
    app.state.hm_store.accounting=LeaseAccounting(backend,mode='internal')
    body={'request_id':str(uuid.uuid4()),'kind':'p2_loaded_model','catalog_id':CATALOG_LLAMA_8B,
          'renter_user_id':DEFAULT_RENTER_SUB,'reserved_hours':1}
    denied=await http_client.post('/api/v1/hypermesh/leases',headers=tenant_headers,json=body)
    assert denied.status_code==422,denied.text
    rows=list(app.state.hm_store.leases_for(tenant_a).values())
    assert rows and all(row.status is not LeaseStatus.OFFERED for row in rows)
    scope=Scope(str(tenant_a),DEFAULT_RENTER_SUB)
    await backend.grant(Mutation(scope,'later-grant'),Quantity(3600000,'milliseconds'))
    accepted=await http_client.post('/api/v1/hypermesh/leases',headers=tenant_headers,
        json=dict(body,request_id=str(uuid.uuid4())))
    assert accepted.status_code==201,accepted.text


@pytest.mark.parametrize('committed', [False, True])
async def test_expired_close_preserves_debt_and_terminalizes(committed):
    from hypermesh_service.store import HypermeshStore
    from hypermesh_service.leases import _settle_renter_close
    owner, row = await funded()
    start = datetime.now(UTC)
    stop = start + timedelta(seconds=12)
    row = row.model_copy(update={'status':LeaseStatus.SUSPENDED, 'activated_at':start,
        'contract_until':start+timedelta(hours=1), 'close_requested_at':stop})
    if committed:
        await owner.backend.commit(owner.mutation(row,'commit'),row.accounting_ref,Quantity(12000,'milliseconds'))
    owner.backend.clock = lambda: row.accounting_expires_at + 1
    store = HypermeshStore()
    store.accounting = owner
    store.leases_for(row.tenant_id)[row.id] = row
    closed = await _settle_renter_close(store,row.tenant_id,row,payment=None,closed_at=stop,stop_completed=True)
    assert closed.status is LeaseStatus.ENDED and closed.ended_at == stop
    reloaded = store.leases_for(row.tenant_id)[row.id]
    assert reloaded.accounting_reconciliation == (None if committed else {
        'status':'expired_unfunded', 'unfunded_quantity':{'amount':12000,'unit':'milliseconds'}})
    assert len(await owner.backend.usage(owner.scope(row))) == 1
    balance = await owner.backend.balance(owner.scope(row),'milliseconds')
    assert balance.reserved.amount == 0
    assert balance.consumed.amount == (12000 if committed else 0)


async def test_organization_lease_quota_preserves_historical_actor_binding():
    org=uuid.uuid4();tenant=uuid.uuid4()
    rows=[lease(tenant_id=tenant,renter_organization_id=org,accounting_backend='org:internal') for _ in range(2)]
    backend=InternalBackend(RepositoryDouble(),authorize=lambda s,o:True,reservation_ttl=32*86400)
    owner=LeaseAccounting(backend,mode='internal')
    await backend.grant(Mutation(owner.scope(rows[0]),'org-grant'),Quantity(7200000,'milliseconds'))
    for row in rows:
        bound=row.model_copy(update=await owner.reserve(row))
        assert bound.accounting_backend=='org:internal'
        start=datetime.now(UTC)
        bound=bound.model_copy(update={'activated_at':start,'contract_until':start+timedelta(hours=1)})
        await owner.finish(bound,stopped_at=start+timedelta(seconds=5))
    assert (await backend.balance(owner.scope(rows[0]),'milliseconds')).consumed.amount==10000
    historical=lease(tenant_id=tenant,renter_organization_id=org)
    assert owner.scope(historical).subject_id==str(historical.renter_user_id)
    assert owner.scope(rows[0]).subject_id=='org:'+str(org)
    with pytest.raises(HTTPException):
        owner.scope(rows[0].model_copy(update={'renter_organization_id':None}))
    # Serialization retains the originally selected mode across restart.
    from hypermesh_service.domain.models import persist_dump
    restored=Lease.model_validate(persist_dump(rows[0]))
    assert owner.scope(restored)==owner.scope(rows[0])


async def test_organization_lease_refuses_old_peer_before_reservation():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from controlplane_accounting import Capabilities
    row=lease(renter_organization_id=uuid.uuid4(),accounting_backend='org:http')
    owner=LeaseAccounting(None,mode='http')
    backend=SimpleNamespace(capabilities=AsyncMock(return_value=Capabilities(owner.scope(row),('milliseconds',),
        ('quote','reserve','commit','release','record_usage','entitlement'))),quote=AsyncMock(),reserve=AsyncMock())
    owner.backend=backend
    with pytest.raises(HTTPException) as error:await owner.reserve(row)
    assert error.value.status_code==501
    backend.quote.assert_not_awaited();backend.reserve.assert_not_awaited()


async def test_internal_offer_defaults_to_renter_without_authorization(
    tenant_a, contract_client, monkeypatch
):
    from conftest import DEFAULT_RENTER_SUB, allow_p2_checkout
    from controlplane_accounting import Scope
    from host_fixture import FYBER_AGX_DEVICE_ID
    from hypermesh_service import leases
    from hypermesh_service.store import new_seeded_store

    store = new_seeded_store()
    allow_p2_checkout(store)
    device = store.devices_for(tenant_a)[FYBER_AGX_DEVICE_ID]

    async def select_host(*args):
        return device

    async def retain_funded_offer(store, paid, payment):
        return paid

    monkeypatch.setattr(leases, "pick_device_with_grace", select_host)
    monkeypatch.setattr(leases, "_start_authorized_lease", retain_funded_offer)
    renter = uuid.UUID(DEFAULT_RENTER_SUB)
    backend = InternalBackend(
        RepositoryDouble(), authorize=lambda scope, op: True, reservation_ttl=32 * 86400
    )
    store.accounting = LeaseAccounting(backend, mode="internal")
    await backend.grant(
        Mutation(Scope(str(tenant_a), str(renter)), "fixture-grant"),
        Quantity(3600000, "milliseconds"),
    )

    offer = await create_offered_lease(
        store,
        None,
        tenant_id=tenant_a,
        body=LeaseCreate(
            request_id=uuid.uuid4(),
            kind=LeaseKind.P2_LOADED_MODEL,
            catalog_id=CATALOG_LLAMA_8B,
            renter_user_id=renter,
            reserved_hours=1,
        ),
        authorization=None,
        contract=contract_client,
    )

    assert offer.purpose == TICKET_PURPOSE_RENTER
    assert offer.status is LeaseStatus.PAID
    assert offer.accounting_ref
    assert store.leases_for(tenant_a)[offer.id] == offer


async def test_competing_internal_offers_claim_host_once(migrated_postgres, contract_client, monkeypatch):
    from conftest import allow_p2_checkout
    from host_fixture import FYBER_AGX_DEVICE_ID
    from hypermesh_service import lease_reconciliation, leases
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID
    from hypermesh_service.store import HypermeshStore, new_seeded_store
    from sqlalchemy import create_engine, text

    tenant = MARKETPLACE_TENANT_ID
    engine = create_engine(migrated_postgres)
    try:
        with engine.begin() as db:
            db.execute(
                text("INSERT INTO tenants (id, name, is_active) VALUES (:id, 'marketplace', true) "
                     "ON CONFLICT (id) DO NOTHING"),
                {"id": tenant},
            )
    finally:
        engine.dispose()

    seed = new_seeded_store()
    allow_p2_checkout(seed)
    device = seed.devices_for(tenant)[FYBER_AGX_DEVICE_ID]
    persist = SqlPersistSession.from_url(migrated_postgres)
    first = HypermeshStore(persist)
    first.devices_for(tenant)[device.id] = device
    first.catalog_for(tenant)[CATALOG_LLAMA_8B] = seed.catalog_for(tenant)[CATALOG_LLAMA_8B]
    second = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    first.accounting = second.accounting = SimpleNamespace(mode="internal")

    # Both replicas select the same host before either can persist the claim.
    both_selected = asyncio.Barrier(2)

    async def select_host(*args):
        await both_selected.wait()
        return device

    # Keep the winning provisional row in place at the funding boundary.
    async def return_claim(store, lease, payment, contract, *, authorization):
        return lease

    monkeypatch.setattr(leases, "pick_device_with_grace", select_host)
    monkeypatch.setattr(lease_reconciliation, "resume_intent", return_claim)

    async def offer(replica):
        return await create_offered_lease(
            replica,
            None,
            tenant_id=tenant,
            body=LeaseCreate(
                request_id=uuid.uuid4(),
                kind=LeaseKind.P2_LOADED_MODEL,
                catalog_id=CATALOG_LLAMA_8B,
                device_id=device.id,
                renter_user_id=uuid.uuid4(),
                reserved_hours=1,
            ),
            authorization=None,
            contract=contract_client,
        )

    results = await asyncio.wait_for(
        asyncio.gather(offer(first), offer(second), return_exceptions=True), timeout=10
    )
    won = [result for result in results if isinstance(result, Lease)]
    refused = [result for result in results if isinstance(result, HTTPException)]
    assert len(won) == len(refused) == 1, results
    assert refused[0].status_code == 409
    assert refused[0].detail.startswith("Device is reserved or has a checkout in progress")
    assert won[0].purpose == TICKET_PURPOSE_RENTER
    first.reload_billing_state(tenant)
    assert [row.id for row in first.leases_for(tenant).values() if row.device_id == device.id] == [won[0].id]
