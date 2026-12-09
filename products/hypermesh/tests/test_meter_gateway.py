"""Gateway drain contracts use isolated HTTP doubles."""
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock
import json
import pytest
from fastapi import HTTPException
from hypermesh_service.meter_gateway import selection, drain


def lease():
    return SimpleNamespace(id=uuid.uuid4(),tenant_id=uuid.uuid4(),activated_at='active',creation_intent={
        'state':'confirmed','meter_terms':{'meters':['token_digest_count','prompt_digest_count']}})


def test_authoritative_meter_selection():
    row=lease();assert selection(row)==['token_digest_count','prompt_digest_count']
    row.creation_intent['state']='pending';assert selection(row)==[]
    assert selection(None)==[]


async def test_drain_checks_scope_and_refuses_missing_config(monkeypatch,tmp_path):
    row=lease();gateway=uuid.uuid4()
    store=SimpleNamespace(tunnels_for=lambda tenant:{'one':SimpleNamespace(lease_id=row.id,assigned_gateway_id=gateway)})
    with pytest.raises(HTTPException) as err:await drain(store,row)
    assert err.value.status_code==503
    token=tmp_path/'token';token.write_text('isolated-unit-secret')
    monkeypatch.setenv('HYPERMESH_METER_GATEWAYS_JSON',json.dumps({str(gateway):{'url':'https://gateway.example','token_file':str(token)}}))
    expected={'tenant_id':str(row.tenant_id),'lease_id':str(row.id),'gateway_id':str(gateway),'drained':True}
    response=SimpleNamespace(status_code=200,json=lambda:expected)
    post=AsyncMock(return_value=response)
    class Client:
        def __init__(self,**kw):assert kw['follow_redirects'] is False and kw['trust_env'] is False
        async def __aenter__(self):return SimpleNamespace(post=post)
        async def __aexit__(self,*args):pass
    monkeypatch.setattr('hypermesh_service.meter_gateway.httpx.AsyncClient',Client)
    row.creation_intent['meter_gateway_id']=str(gateway)
    store.tunnels_for=lambda tenant:{}
    await drain(store,row)
    assert post.call_args.kwargs['headers']['X-Tenant-ID']==str(row.tenant_id)
    expected['lease_id']=str(uuid.uuid4())
    with pytest.raises(HTTPException):await drain(store,row)


async def test_close_waits_before_changing_lease_state(monkeypatch):
    from hypermesh_service.leases import cancel_renter_lease
    from hypermesh_service.domain.models import Lease,LeaseStatus
    from hypermesh_service.store import HypermeshStore
    from hypermesh_service.persist import MemoryPersistSession
    from datetime import datetime,UTC
    row=lease()
    saved=Lease(id=row.id,tenant_id=row.tenant_id,renter_user_id=uuid.uuid4(),kind='p2_loaded_model',class_id='',
        reserved_hours=1,status=LeaseStatus.ACTIVE,created_at=datetime.now(UTC),activated_at=datetime.now(UTC),creation_intent=row.creation_intent)
    store=HypermeshStore(MemoryPersistSession())
    store.leases_for(row.tenant_id)[row.id]=saved
    refuse=AsyncMock(side_effect=HTTPException(503,'pending counts'))
    monkeypatch.setattr('hypermesh_service.meter_gateway.drain',refuse)
    with pytest.raises(HTTPException):await cancel_renter_lease(store,row.tenant_id,row.id)
    current=store.leases_for(row.tenant_id)[row.id]
    assert current.status==LeaseStatus.ACTIVE and current.close_requested_at is None


def test_stop_releases_tunnel_but_retains_meter_gateway():
    from hypermesh_service.tunnels import detach_lease_ticket
    from hypermesh_service.domain.models import TunnelStatus
    from datetime import datetime,UTC
    row=lease();row.ended_at=None
    from hypermesh_service.meter_gateway import bound_intent
    gateway=uuid.uuid4();row.creation_intent=bound_intent(row,gateway)
    class Tunnel(SimpleNamespace):
        def model_copy(self,update):return Tunnel(**(vars(self)|update))
    tunnel=Tunnel(id=uuid.uuid4(),lease_id=row.id,status=TunnelStatus.ALLOCATED,expires_at=None)
    tunnels={tunnel.id:tunnel}
    store=SimpleNamespace(leases_for=lambda t:{row.id:row},tunnels_for=lambda t:tunnels)
    detach_lease_ticket(store,row.tenant_id,row.id)
    assert tunnels[tunnel.id].lease_id is None
    assert row.creation_intent["meter_gateway_id"]==str(gateway)
    row.ended_at=datetime.now(UTC)
    detach_lease_ticket(store,row.tenant_id,row.id)
    assert tunnels[tunnel.id].lease_id is None


async def test_offline_claim_waits_for_gateway_counts(monkeypatch):
    from hypermesh_service import lease_heartbeat_loss as loss
    from datetime import datetime,UTC,timedelta
    row=lease();row.device_id=uuid.uuid4();row.failed_at=None
    row.status='active';row.activated_at=datetime.now(UTC)-timedelta(hours=1)
    store=SimpleNamespace(leases_with_status=lambda *a:[row],devices_for=lambda t:{},claim_lease_transition=lambda *a,**kw:pytest.fail('Premature failure claim'))
    monkeypatch.setattr(loss,'_stale_window_s',lambda *a:1)
    monkeypatch.setattr(loss,'offline_deadline',lambda *a,**kw:row.activated_at)
    monkeypatch.setattr(loss,'last_sign_of_life',lambda *a:row.activated_at)
    calls=[]
    monkeypatch.setattr('hypermesh_service.leases.revoke_tunnels_for_lease',lambda *a:calls.append('detach'))
    monkeypatch.setattr('hypermesh_service.leases.revoke_lease_ticket',lambda *a:calls.append('revoke'))
    monkeypatch.setattr('hypermesh_service.leases._enqueue_lease_stop',lambda *a:calls.append('stop'))
    async def pending(*args):
        assert calls==['detach','revoke','stop']
        raise HTTPException(503,'pending')
    monkeypatch.setattr('hypermesh_service.meter_gateway.drain',pending)
    assert await loss.fail_offline_leases_for_tenant(store,row.tenant_id,None)==[]


async def test_security_actions_revoke_without_waiting_for_drain(monkeypatch):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import LeaseStatus
    from dataclasses import dataclass
    class Row(SimpleNamespace):
        def model_copy(self,update):return Row(**(vars(self)|update))
    for action in ('suspend','stop'):
        row=Row(**vars(lease()),status=LeaseStatus.ACTIVE,close_requested_at=None)
        saved={row.id:row};calls=[]
        store=SimpleNamespace(leases_for=lambda t:saved)
        monkeypatch.setattr(leases,'revoke_tunnels_for_lease',lambda *a:calls.append('detach'))
        monkeypatch.setattr(leases,'revoke_lease_ticket',lambda *a:calls.append('revoke'))
        monkeypatch.setattr(leases,'_enqueue_lease_stop',lambda *a:calls.append('stop'))
        monkeypatch.setattr(leases,'record_lease_audit',lambda *a,**kw:None)
        monkeypatch.setattr(leases,'fail_lease',AsyncMock(side_effect=HTTPException(503,'pending')))
        if action=='stop':
            with pytest.raises(HTTPException):await leases._apply_lease_violation(store,row.tenant_id,row.id,action=action)
            assert calls==['detach','revoke','stop']
        else:
            await leases._apply_lease_violation(store,row.tenant_id,row.id,action=action)
            assert calls==['detach','revoke'] and saved[row.id].status==LeaseStatus.SUSPENDED


async def test_pending_drain_does_not_skip_other_offline_leases(monkeypatch):
    from hypermesh_service import lease_heartbeat_loss as loss
    from datetime import datetime,UTC,timedelta
    first=lease();second=lease();second.tenant_id=first.tenant_id
    for row in (first,second):
        row.device_id=uuid.uuid4();row.failed_at=None;row.status='active';row.activated_at=datetime.now(UTC)-timedelta(hours=1)
    claimed=[]
    revoked=[]
    monkeypatch.setattr('hypermesh_service.leases.revoke_tunnels_for_lease',lambda s,t,l:revoked.append(l))
    monkeypatch.setattr('hypermesh_service.leases.revoke_lease_ticket',lambda *a:None)
    monkeypatch.setattr('hypermesh_service.leases._enqueue_lease_stop',lambda *a:None)
    store=SimpleNamespace(leases_with_status=lambda *a:[first,second],devices_for=lambda t:{},claim_lease_transition=lambda t,l,**kw:claimed.append(l) or True)
    monkeypatch.setattr(loss,'_stale_window_s',lambda *a:1)
    monkeypatch.setattr(loss,'offline_deadline',lambda row,*a,**kw:row.activated_at)
    monkeypatch.setattr(loss,'last_sign_of_life',lambda row,*a:row.activated_at)
    async def drain(store,row):
        if row.id==first.id:raise HTTPException(503,'pending')
    monkeypatch.setattr('hypermesh_service.meter_gateway.drain',drain)
    monkeypatch.setattr(loss,'fail_lease',AsyncMock(return_value=second))
    assert await loss.fail_offline_leases_for_tenant(store,first.tenant_id,None)==[second]
    assert claimed==[second.id]
    assert revoked==[first.id,second.id]


def test_meter_gateway_binding_cannot_be_retargeted():
    from hypermesh_service.meter_gateway import bound_intent
    row=lease();gateway=uuid.uuid4()
    row.creation_intent=bound_intent(row,gateway)
    assert bound_intent(row,gateway)==row.creation_intent
    with pytest.raises(HTTPException):bound_intent(row,uuid.uuid4())


def test_draining_counts_replay_only_committed_quantity_after_detachment():
    from test_meter_forwarding import admitted_owner,record
    from hypermesh_service.meter_readings import MeterReadingError
    store,tenant,lease,row,gateway,batch=admitted_owner()
    first=record(store,tenant,lease,gateway_id=gateway,batch_id=batch)
    store.rows['tunnels'][str(tenant)]={}
    store.rows['tickets'][str(tenant)]={}
    row['status']='suspended'
    assert record(store,tenant,lease,gateway_id=gateway,batch_id=batch)==first
    with pytest.raises(MeterReadingError):record(store,tenant,lease,gateway_id=gateway,batch_id='fresh')
    with pytest.raises(MeterReadingError):record(store,tenant,lease,gateway_id=uuid.uuid4(),batch_id=batch)

    with pytest.raises(MeterReadingError,match='conflicting_reading'):
        record(store,tenant,lease,gateway_id=gateway,batch_id=batch,quantity=101)


async def test_direct_failure_revokes_before_unavailable_drain(monkeypatch):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import LeaseStatus
    row=lease();row.status=LeaseStatus.ACTIVE;calls=[]
    store=SimpleNamespace(leases_for=lambda t:{row.id:row})
    monkeypatch.setattr(leases,'revoke_tunnels_for_lease',lambda *a:calls.append('detach'))
    monkeypatch.setattr(leases,'revoke_lease_ticket',lambda *a:calls.append('revoke'))
    monkeypatch.setattr(leases,'_enqueue_lease_stop',lambda *a:calls.append('stop'))
    async def drain(*args):
        assert calls==['detach','revoke','stop']
        raise HTTPException(503,'pending')
    monkeypatch.setattr('hypermesh_service.meter_gateway.drain',drain)
    with pytest.raises(HTTPException):await leases.fail_lease(store,row.tenant_id,row.id,reason='instance_check_failed')


def test_revoked_host_peer_cannot_submit_new_batch():
    from test_meter_forwarding import owner,record
    from hypermesh_service.meter_readings import MeterReadingError
    store,tenant,lease,row=owner();gateway=uuid.uuid4()
    row['creation_intent']['meter_gateway_id']=str(gateway)
    store.rows['tunnels']={str(tenant):{'unit':{'lease_id':str(lease),'assigned_gateway_id':str(gateway),'status':'revoked'}}}
    with pytest.raises(MeterReadingError):record(store,tenant,lease,gateway_id=gateway)


async def test_retirement_disables_host_even_when_digest_settlement_waits(monkeypatch):
    from hypermesh_service import deenroll
    class Device(SimpleNamespace):
        def model_copy(self,update):return Device(**(vars(self)|update))
    device=Device(id=uuid.uuid4(),enrolled=True,archived_at=None,device_secret_hash='unit')
    tenant=uuid.uuid4();calls=[];saved=[]
    store=SimpleNamespace(devices_for=lambda t:{device.id:device},active_lease_on_device=lambda *a:SimpleNamespace(id=uuid.uuid4()))
    monkeypatch.setattr('hypermesh_service.machine_identity.revoke_retired_host',AsyncMock())
    monkeypatch.setattr(deenroll,'revoke_tunnels_for_device',lambda *a, **kw:calls.append('peer_revoked'))
    async def fail(*a,**kw):
        assert calls==['peer_revoked']
        raise HTTPException(503,'pending counts')
    monkeypatch.setattr(deenroll,'fail_lease',fail)
    monkeypatch.setattr(deenroll,'write_transition',lambda store,kind,row:saved.append(row))
    monkeypatch.setattr('hypermesh_service.enrollment_guard.note_deenrollment',lambda *a:None)
    with pytest.raises(HTTPException):await deenroll.deenroll_device(store,tenant,device.id)
    assert saved and saved[0].enrolled is False and saved[0].device_secret_hash is None


async def test_ordinary_expiry_keeps_only_committed_quantities(monkeypatch):
    from datetime import datetime,UTC,timedelta
    from test_lease_renew import _plant_active
    from hypermesh_service.store import new_seeded_store
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID
    from hypermesh_service import leases
    from hypermesh_service.meter_readings import MeterReadingError
    store=new_seeded_store();tenant=MARKETPLACE_TENANT_ID
    row=_plant_active(store,now=datetime.now(UTC))
    issued=store.tickets_for(tenant)[row.id]
    gateway=issued.assigned_gateway_id
    row=row.model_copy(update={'billing_record_id':uuid.uuid4(),'payment_currency':'usd','creation_intent':{
        'state':'confirmed','meter_gateway_id':str(gateway),'meters':['token_digest_count'],
        'meter_terms':{'meters':['token_digest_count'],'per_1k_token_cents':15}}})
    store.leases_for(tenant)[row.id]=row
    batch=str(uuid.uuid4())
    store._persist.admit_meter_batch(tenant,row.id,batch_id=batch,gateway_id=gateway,meters=['token_digest_count'])
    store._persist.record_pending_meter(tenant,row.id,gateway_id=gateway,meter='token_digest_count',quantity=10,batch_id=batch)
    leases.expire_due_tickets(store,tenant,now=issued.exp+timedelta(seconds=1))
    assert row.id not in store.tickets_for(tenant)
    assert store.tunnel_for_lease(tenant,row.id) is None
    with pytest.raises(MeterReadingError):store._persist.admit_meter_batch(tenant,row.id,batch_id=str(uuid.uuid4()),gateway_id=gateway,meters=['token_digest_count'])
    async def drain(*args):
        assert store._persist.record_pending_meter(tenant,row.id,gateway_id=gateway,meter='token_digest_count',quantity=10,batch_id=batch)['quantity']==10
    async def settle(*args,**kw):
        assert store.tunnel_for_lease(tenant,row.id) is None
        raise HTTPException(503,'Payment pending')
    monkeypatch.setattr('hypermesh_service.meter_gateway.drain',drain)
    monkeypatch.setattr(leases,'_settle_renter_close',settle)
    with pytest.raises(HTTPException):await leases._complete_lease_window(store,row,payment=SimpleNamespace(),stop_completed=True)


def test_admission_refuses_expired_ticket_and_conflicting_meter_set():
    from datetime import datetime,UTC,timedelta
    from test_meter_forwarding import admitted_owner
    from hypermesh_service.meter_readings import MeterReadingError
    store,tenant,lease,row,gateway,batch=admitted_owner()
    with pytest.raises(MeterReadingError,match='conflicting_admission'):
        store.admit_meter_batch(tenant,lease,batch_id=batch,gateway_id=gateway,meters=['prompt_digest_count'])
    store.rows['tickets'][str(tenant)][str(lease)]['exp']=(datetime.now(UTC)-timedelta(seconds=1)).isoformat()
    with pytest.raises(MeterReadingError,match='ticket_expired'):
        store.admit_meter_batch(tenant,lease,batch_id=str(uuid.uuid4()),gateway_id=gateway,meters=['token_digest_count'])
    assert store.admit_meter_batch(tenant,lease,batch_id=batch,gateway_id=gateway,meters=['token_digest_count'])['batch_id']==batch


def test_sql_admission_checks_ticket_and_replays_frozen_scope():
    from test_meter_forwarding import admitted_owner
    from hypermesh_service.meter_admission import admit_sql
    from hypermesh_service.meter_readings import MeterReadingError
    from datetime import datetime,UTC,timedelta
    store,tenant,lease,row,gateway,batch=admitted_owner()
    class Result:
        def __init__(self,row):self.row=row
        def mappings(self):return self
        def first(self):return self.row
    class Session:
        def __init__(self):self.prior=None;self.exp=datetime.now(UTC)+timedelta(hours=1);self.queries=[];self.writes=[]
        def execute(self,sql,args):
            sql=str(sql);self.queries.append(sql)
            if sql.startswith('SELECT *'):return Result(row)
            if sql.startswith('SELECT gateway_id,meters'):return Result(self.prior)
            if sql.startswith('SELECT assigned_gateway_id'):return Result({'assigned_gateway_id':gateway,'exp':self.exp})
            if sql.startswith('SELECT id'):return Result({'id':uuid.uuid4()})
            self.writes.append(args);return Result(None)
    db=Session()
    original=admit_sql(db,tenant,lease,batch_id=batch,gateway_id=gateway,meters=['token_digest_count'])
    assert len(db.writes)==1 and 'FOR UPDATE' in db.queries[0]
    assert any('clock_timestamp()' in q and 'FOR SHARE' in q for q in db.queries)
    db.prior={'gateway_id':gateway,'meters':['token_digest_count']}
    db.exp=datetime.now(UTC)-timedelta(hours=1)
    assert admit_sql(db,tenant,lease,batch_id=batch,gateway_id=gateway,meters=['token_digest_count'])==original
    with pytest.raises(MeterReadingError):admit_sql(db,tenant,lease,batch_id=batch,gateway_id=uuid.uuid4(),meters=['token_digest_count'])
    db.prior=None
    with pytest.raises(MeterReadingError,match='ticket_expired'):admit_sql(db,tenant,lease,batch_id=str(uuid.uuid4()),gateway_id=gateway,meters=['token_digest_count'])
    assert len(db.writes)==1
