"""Scheduled installed-owner cases; all resource setup/reset belongs to Infra.

Contract authority, physical host observations and event transport are named
substitutes. Lease storage and accounting mutations use real PostgreSQL.
"""
from contextlib import nullcontext
import asyncio
from datetime import UTC, datetime, timedelta
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import uuid

import pytest
from fastapi import HTTPException
from controlplane_accounting import Scope, AccountingError
from controlplane_accounting.backends import InternalBackend, NoneBackend
from controlplane_accounting.repository import PostgresRepository
from hypermesh_service.accounting import LeaseAccounting
from hypermesh_service.domain.models import LeaseCreate, LeaseStatus
from hypermesh_service.leases import create_offered_lease, cancel_renter_lease, complete_green_window
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore
from hypermesh_service.seed import CATALOG_LLAMA_8B
from hypermesh_service.ticket_signing import signing_key
from hypermesh_ticket import TicketError

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def require_fixture_signing():
    try:
        signing_key()
    except TicketError:
        raise RuntimeError('plane-accounting-ticket-signing-unavailable') from None


async def require_http_accounting(backend, config):
    subjects = (config['renter_id'], 'org:' + config['organization_id'],
                'org:' + config['other_organization_id'])
    for subject in subjects:
        try:
            balance = await backend.balance(Scope(config['tenant_id'], subject), 'milliseconds')
        except AccountingError:
            raise RuntimeError('plane-accounting-http-balance-unavailable') from None
        if balance.available.unit != 'milliseconds':
            raise RuntimeError('plane-accounting-http-fixture-unit-mismatch')


def require_one_offer(results, mode):
    if mode == 'http':
        for result in results:
            if isinstance(result, HTTPException) and result.status_code == 503:
                raise RuntimeError('plane-accounting-http-offer-unavailable') from None
    assert sum(isinstance(result, tuple) for result in results) == 1
    rejected = next(result for result in results if isinstance(result, Exception))
    assert isinstance(rejected, HTTPException) and rejected.status_code in (409, 422)


@pytest.fixture(params=['internal','none','http'])
async def owner(request, monkeypatch):
    require_fixture_signing()
    fixture_path = Path(os.environ['PLANE_ACCOUNTING_FIXTURE_SCRIPT'])
    spec = importlib.util.spec_from_file_location('plane_accounting_fixture',fixture_path)
    fixture = importlib.util.module_from_spec(spec); spec.loader.exec_module(fixture)
    fixture.environment(os.environ)
    subprocess.run([sys.executable,str(fixture_path),'reset-case'],check=True,timeout=90)
    config = json.loads(Path(os.environ['PLANE_ACCOUNTING_SCOPES']).read_text())
    directory = Path(os.environ['PLANE_ACCOUNTING_FIXTURE_DIR'])
    url = (directory/'owner-url').read_text().strip()
    contract = fixture.install_stubs(monkeypatch)
    mode = request.param
    clients = []
    server = fixture.payment_server(directory) if mode == 'http' else nullcontext(None)
    try:
        with server as payment_url:
            def replica():
                if mode == 'http':
                    from controlplane_accounting.http import HttpBackend
                    backend = HttpBackend(
                        payment_url,
                        token=os.environ['PLANE_ACCOUNTING_PAYMENT_TOKEN'],
                        authorize=lambda scope, operation: True,
                        units=('milliseconds',),
                        allow_insecure_local=True,
                    )
                    clients.append(backend)
                else:
                    backend_type = InternalBackend if mode == 'internal' else NoneBackend
                    backend = backend_type(PostgresRepository(url.replace('postgresql+psycopg://','postgresql://',1)),
                                           authorize=lambda scope, operation: operation!='grant',reservation_ttl=32*86400)
                store = HypermeshStore(SqlPersistSession.from_url(url))
                store.accounting = LeaseAccounting(backend,mode=mode)
                return store
            try:
                if mode == 'http':
                    await require_http_accounting(replica().accounting.backend, config)
                yield config, replica, contract, fixture
            finally:
                for client in clients: await client.aclose()
    finally:
        subprocess.run([sys.executable,str(fixture_path),'reset-case'],check=True,timeout=90)


async def offer(owner, store=None, request_id=None, organization_id=None):
    config, replica, contract, _ = owner
    store = store or replica()
    body = LeaseCreate(request_id=uuid.UUID(request_id or config['request_id']),
        kind='p2_loaded_model',catalog_id=CATALOG_LLAMA_8B,reserved_hours=1,
        renter_user_id=uuid.UUID(config['renter_id']))
    row = await create_offered_lease(store,None,tenant_id=uuid.UUID(config['tenant_id']),body=body,
        authorization=None,renter_user_id=uuid.UUID(config['renter_id']),contract=contract,
        renter_organization_id=uuid.UUID(organization_id) if organization_id else None)
    return store, row


async def test_offer_replay_and_replica_reload(owner):
    config, replica, _, _ = owner
    store, first = await offer(owner)
    assert first.accounting_ref and first.status is LeaseStatus.STARTING
    other, replay = await offer(owner,replica())
    assert replay.accounting_ref == first.accounting_ref
    assert replay.accounting_expires_at == first.accounting_expires_at
    assert other.leases_for(uuid.UUID(config['other_tenant_id'])).get(first.id) is None
    backend = other.accounting.backend
    try:
        entitlement = await backend.entitlement(Scope(config['tenant_id'],config['other_renter_id']),
            other.accounting.resource(first))
    except AccountingError as exc:
        assert exc.code == 'forbidden'
    else:
        assert not entitlement.allowed
    assert (await backend.balance(other.accounting.scope(first),'milliseconds')).reserved.amount == 3600000


async def test_simulated_delivery_commits_partial_quantity_once(owner):
    _, replica, _, fixture = owner
    store, row = await offer(owner)
    active = await fixture.simulate_host_start(store,row)
    assert active.status is LeaseStatus.ACTIVE
    # Baseline replicas set tenant scope but cannot reconcile neutral usage.
    # The database must reject their terminal write before accounting is lost.
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    with pytest.raises(DBAPIError) as incompatible:
        with store._persist.session_factory() as session:
            session.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),{'tenant':str(active.tenant_id)})
            session.execute(text("UPDATE hypermesh_leases SET status='ended',ended_at=now() WHERE tenant_id=:tenant AND id=:id"),
                {'tenant':active.tenant_id,'id':active.id})
            session.commit()
    assert getattr(incompatible.value.orig,'sqlstate',None)=='42501'
    await asyncio.sleep(.01)
    closed = await cancel_renter_lease(store,active.tenant_id,active.id,stop_completed=True)
    assert closed.ended_at is not None
    fresh = replica()
    replay = await cancel_renter_lease(fresh,active.tenant_id,active.id,stop_completed=True)
    assert replay.ended_at == closed.ended_at
    scope = fresh.accounting.scope(active)
    backend = fresh.accounting.backend
    balance = await backend.balance(scope, 'milliseconds')
    assert balance.reserved.amount == 0
    assert 0 < balance.consumed.amount < 3600000
    if fresh.accounting.mode == 'http':
        assert fixture.payment_usage_count(scope, fresh.accounting.resource(active)) == 1
    else:
        assert len(await backend.usage(scope)) == 1


async def test_interrupted_release_recovers_frozen_close(owner,monkeypatch):
    _, replica, _, fixture = owner
    store, row = await offer(owner)
    active = await fixture.simulate_host_start(store,row)
    async def unavailable(*args):
        raise AccountingError('unavailable')
    monkeypatch.setattr(store.accounting.backend,'release',unavailable)
    with pytest.raises(HTTPException) as error:
        await cancel_renter_lease(store,active.tenant_id,active.id,stop_completed=True)
    assert error.value.status_code == 503
    claimed = store.leases_for(active.tenant_id)[active.id]
    assert claimed.close_requested_at is not None and claimed.ended_at is None
    fresh = replica()
    finished = await cancel_renter_lease(fresh,active.tenant_id,active.id,stop_completed=True)
    assert finished.ended_at == claimed.close_requested_at
    assert (await fresh.accounting.backend.balance(fresh.accounting.scope(active),'milliseconds')).reserved.amount == 0


async def test_simulated_complete_window_is_bounded(owner):
    _, replica, _, fixture = owner
    store, row = await offer(owner)
    active = await fixture.simulate_host_start(store,row)
    # Named simulated delivery clock: no physical one-hour execution is claimed.
    active = active.model_copy(update={'activated_at':datetime.now(UTC)-timedelta(hours=1,seconds=1)})
    store.leases_for(active.tenant_id)[active.id] = active
    completed = await complete_green_window(store,active.tenant_id,active.id,payment=None)
    # A pending host stop can be acknowledged by the declared host substitute.
    if completed.ended_at is None:
        from hypermesh_service.leases import _complete_lease_window
        completed = await _complete_lease_window(store,completed,payment=None,stop_completed=True)
    assert completed.status is LeaseStatus.ENDED
    fresh = replica()
    balance = await fresh.accounting.backend.balance(fresh.accounting.scope(active),'milliseconds')
    assert balance.consumed.amount == 3600000 and balance.reserved.amount == 0


async def test_competing_replica_offers_cannot_double_allocate_host(owner):
    config, replica, _, _ = owner
    first, second = replica(), replica()
    results = await asyncio.gather(offer(owner, first),
        offer(owner, second, config['second_request_id']), return_exceptions=True)
    require_one_offer(results, first.accounting.mode)



async def test_organization_lease_reloads_and_releases_original_quota(owner):
    config,replica,_,_=owner
    store,row=await offer(owner,organization_id=config['organization_id'])
    assert row.accounting_backend=='org:'+store.accounting.mode
    assert store.accounting.scope(row).subject_id=='org:'+config['organization_id']
    fresh=replica()
    _,again=await offer(owner,fresh,organization_id=config['organization_id'])
    assert again.accounting_ref==row.accounting_ref
    closed=await cancel_renter_lease(fresh,row.tenant_id,row.id,stop_completed=True)
    assert closed.ended_at is not None
    quota=await fresh.accounting.backend.balance(fresh.accounting.scope(closed),'milliseconds')
    assert quota.reserved.amount==quota.consumed.amount==0
    actor=await fresh.accounting.backend.balance(Scope(config['tenant_id'],config['renter_id']),'milliseconds')
    assert actor.reserved.amount==actor.consumed.amount==0


async def test_organization_lease_retarget_and_older_writer_are_refused(owner):
    config,replica,_,_=owner
    store,row=await offer(owner,organization_id=config['organization_id'])
    with pytest.raises(HTTPException) as changed:
        await offer(owner,replica(),organization_id=config['other_organization_id'])
    assert changed.value.status_code==409
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError
    for compatible in (False,True):
        with pytest.raises(DBAPIError) as refused:
            with store._persist.session_factory() as session:
                session.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true),set_config('app.plane_accounting_writer','1',true)"),{'tenant':str(row.tenant_id)})
                if compatible:
                    session.execute(text("SELECT set_config('app.plane_organization_accounting_writer','1',true)"))
                    session.execute(text('UPDATE hypermesh_leases SET renter_organization_id=:org WHERE id=:id'),{'org':config['other_organization_id'],'id':row.id})
                else:
                    session.execute(text("UPDATE hypermesh_leases SET status='ended' WHERE id=:id"),{'id':row.id})
                session.commit()
        assert getattr(refused.value.orig,'sqlstate',None)=='42501'
