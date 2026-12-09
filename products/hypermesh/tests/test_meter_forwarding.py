"""Named meter commands are immutable and atomic with their owner notification."""
from copy import deepcopy
from datetime import UTC, datetime
import uuid
import pytest
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.meter_forwarding import notification, command
from hypermesh_service.meter_readings import MeterReadingError


def owner():
    tenant,lease=uuid.uuid4(),uuid.uuid4()
    row=dict(id=str(lease),tenant_id=str(tenant),renter_user_id=str(uuid.uuid4()),
        contract_id=str(uuid.uuid4()),billing_record_id=str(uuid.uuid4()),payment_currency='usd',status='active',
        creation_intent={'state':'confirmed','meters':['token_digest_count','prompt_digest_count'],
            'meter_terms':{'meters':['token_digest_count','prompt_digest_count'],'per_1k_token_cents':15}})
    store=MemoryPersistSession({'leases':{str(tenant):{str(lease):row}}})
    return store,tenant,lease,row


def record(store,tenant,lease,**changes):
    return store.record_pending_meter(tenant,lease,**(dict(meter='token_digest_count',quantity=100,batch_id='batch-1')|changes))


def test_one_reading_forward_and_notification_on_replay():
    store,tenant,lease,row=owner()
    first=record(store,tenant,lease)
    assert record(store,tenant,lease)==first
    assert len(store.rows['meter_forwards'][str(tenant)])==len(store.outbox)==1
    payload=store.rows['meter_forwards'][str(tenant)][first['id']]
    assert payload['terms']['per_1k_token_cents']==15
    row['creation_intent']['meter_terms']['per_1k_token_cents']=99
    assert payload['terms']['per_1k_token_cents']==15
    with pytest.raises(MeterReadingError,match='conflicting_reading'):
        record(store,tenant,lease,quantity=101)
    row['status']='ended'
    assert record(store,tenant,lease)==first
    with pytest.raises(MeterReadingError,match='inactive_lease'):
        record(store,tenant,lease,batch_id='new')


def test_event_failure_rolls_back_reading_and_forward():
    store,tenant,lease,row=owner()
    class Sink:
        def append(self,item):raise RuntimeError('outbox failed')
    store.event_sink=Sink()
    before=deepcopy(store.rows)
    with pytest.raises(RuntimeError,match='outbox failed'):record(store,tenant,lease)
    assert store.rows==before and not store.outbox


def test_undeclared_and_other_tenant_never_queue():
    store,tenant,lease,row=owner()
    row['creation_intent']['meter_terms']['meters']=['token_digest_count']
    with pytest.raises(MeterReadingError,match='undeclared_meter'):
        record(store,tenant,lease,meter='prompt_digest_count')
    assert record(store,uuid.uuid4(),lease) is None
    assert not store.rows.get('meter_forwards') and not store.outbox


def test_settlement_waits_for_stopped_lease_and_drained_commands():
    store,tenant,lease,row=owner()
    class Sender:
        def __init__(self):self.calls=[]
        def settle(self,terms):self.calls.append(terms)
    sender=Sender()
    with pytest.raises(MeterReadingError,match='lease_not_stopped'):store.finish_meter(tenant,lease,sender)
    first=record(store,tenant,lease)
    row['status']='suspended';row['close_requested_at']=datetime.now(UTC).isoformat()
    with pytest.raises(MeterReadingError,match='readings_pending'):store.finish_meter(tenant,lease,sender)
    assert not sender.calls
    store.rows['meter_forwards'][str(tenant)].pop(first['id'])
    assert store.finish_meter(tenant,lease,sender)=={'status':'digest_settled'}
    assert sender.calls[0]['per_1k_token_cents']==15


async def test_named_close_drains_before_legacy_money_calls(monkeypatch):
    from hypermesh_service.leases import uncharge_undelivered_remainder
    from hypermesh_service.domain.models import Lease,LeaseKind,LeaseStatus
    from hypermesh_service.store import HypermeshStore
    from fastapi import HTTPException
    store,tenant,identifier,row=owner()
    row.update(kind='p2_loaded_model',class_id='',reserved_hours=1,created_at=datetime.now(UTC).isoformat())
    lease=Lease.model_validate(row)
    real=HypermeshStore(store)
    class Sender:
        def __init__(self):self.calls=[]
        def settle(self,body):self.calls.append(body)
    sender=Sender();real.meter_sender=sender
    record(store,tenant,identifier)
    row['failed_at']=datetime.now(UTC).isoformat()
    with pytest.raises(HTTPException,match='503'):
        await uncharge_undelivered_remainder(real,lease,None)
    assert not sender.calls
    store.rows['meter_forwards'][str(tenant)]={}
    assert await uncharge_undelivered_remainder(real,lease,None)=={'status':'digest_settled'}
    assert len(sender.calls)==1


def test_digest_lease_never_exports_time_based_payout():
    from hypermesh_service.lease_outcomes import outcome_from_row
    _,tenant,identifier,row=owner()
    row.update(status='ended',ended_at=datetime.now(UTC).isoformat(),gross_cents=10000)
    assert outcome_from_row({'lease':row,'host_org':uuid.uuid4(),'wallet':None},tenant,identifier) is None




def admitted_owner():
    from datetime import timedelta
    store,tenant,lease,row=owner();gateway=uuid.uuid4();batch=str(uuid.uuid4())
    row['creation_intent']['meter_gateway_id']=str(gateway)
    store.rows['tunnels']={str(tenant):{'unit':{'lease_id':str(lease),'assigned_gateway_id':str(gateway),'status':'allocated'}}}
    store.rows['tickets']={str(tenant):{str(lease):{'assigned_gateway_id':str(gateway),'exp':(datetime.now(UTC)+timedelta(hours=1)).isoformat()}}}
    store.admit_meter_batch(tenant,lease,batch_id=batch,gateway_id=gateway,meters=['token_digest_count'])
    return store,tenant,lease,row,gateway,batch


def test_gateway_reading_requires_admitted_batch():
    store,tenant,lease,row,gateway,batch=admitted_owner()
    with pytest.raises(MeterReadingError,match='batch_not_admitted'):record(store,tenant,lease,gateway_id=gateway)
    assert record(store,tenant,lease,gateway_id=gateway,batch_id=batch)['quantity']==100
    with pytest.raises(MeterReadingError):record(store,tenant,lease,gateway_id=uuid.uuid4(),batch_id=batch)


async def test_unconfirmed_meter_offer_uses_existing_cancellation_path():
    from hypermesh_service.leases import uncharge_undelivered_remainder
    from hypermesh_service.domain.models import Lease
    from hypermesh_service.store import HypermeshStore
    from unittest.mock import AsyncMock
    store,tenant,identifier,row=owner()
    row.update(kind='p2_loaded_model',class_id='',reserved_hours=1,
               status='offered',created_at=datetime.now(UTC).isoformat(),gross_cents=100)
    row['creation_intent']['state']='pending'
    row['contract_id']=None
    lease=Lease.model_validate(row)
    payment=AsyncMock()
    await uncharge_undelivered_remainder(HypermeshStore(store),lease,payment)
    payment.uncharge_undelivered.assert_awaited_once()


@pytest.mark.parametrize('state', ['expired', 'detached', 'suspended'])
def test_admitted_id_cannot_introduce_quantity_after_revocation(state):
    from datetime import timedelta
    store,tenant,lease,row,gateway,batch=admitted_owner()
    if state == 'expired':
        store.rows['tickets'][str(tenant)][str(lease)]['exp']=(datetime.now(UTC)-timedelta(seconds=1)).isoformat()
    elif state == 'detached':
        store.rows['tunnels'][str(tenant)]={}
    else:
        row['status']='suspended'
    with pytest.raises(MeterReadingError):
        record(store,tenant,lease,gateway_id=gateway,batch_id=batch,quantity=2**63-1)
    assert not store.rows.get('meter_readings') and not store.outbox


@pytest.mark.parametrize('state', ['expired', 'detached', 'suspended'])
def test_sql_first_quantity_requires_current_authority(state, monkeypatch):
    from datetime import timedelta
    from hypermesh_service import meter_forwarding
    store,tenant,lease,row,gateway,batch=admitted_owner()
    if state == 'suspended':row['status']='suspended'
    queries=[]
    class Result:
        def __init__(self, row):self.row=row
        def mappings(self):return self
        def first(self):return self.row
    class Session:
        def execute(self, sql, params):
            sql=str(sql);queries.append(sql)
            if sql.startswith('SELECT *'):return Result(row)
            if sql.startswith('SELECT r.id'):return Result(None)
            if sql.startswith('SELECT gateway_id,meters'):return Result({'gateway_id':gateway,'meters':['token_digest_count']})
            if sql.startswith('SELECT assigned_gateway_id'):
                return Result({'assigned_gateway_id':gateway,'exp':datetime.now(UTC)+timedelta(hours=-1 if state=='expired' else 1)})
            if sql.startswith('SELECT id'):return Result(None if state=='detached' else {'id':uuid.uuid4()})
            pytest.fail('unexpected write')
    monkeypatch.setattr(meter_forwarding,'record_sql',lambda *a,**k:pytest.fail('quantity must not be committed'))
    with pytest.raises(MeterReadingError):
        meter_forwarding.record_pending(Session(),tenant,lease,gateway_id=gateway,meter='token_digest_count',quantity=2**63-1,batch_id=batch)
    assert any('exp>clock_timestamp() FOR SHARE' in q for q in queries)
    assert any("status='allocated' FOR SHARE" in q for q in queries)
