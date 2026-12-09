"""Real owner transactions for explicit existing-host lab designation."""
import asyncio
from datetime import UTC, datetime
import uuid

import jwt
import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError
import test_host_registration_postgres as fixtures
from api.core.config import settings
from hypermesh_service import lab_hosts as lab
from hypermesh_service.models import HypermeshDevice, HypermeshJob, HypermeshLabHostDesignation

plane=fixtures.plane
pytestmark=pytest.mark.integration


def admin_headers(person):
    original=fixtures.headers(person,client='controlplane-frontend')['Authorization'].split(' ',1)[1]
    claims=jwt.decode(original,options={'verify_signature':False})
    claims.update(scope_kind='network',scope_version=1,network_id='hyperme.sh',organization_id=None,amr=['pwd'],realm_access={'roles':['network:admin']})
    token=jwt.encode(claims,settings.usable_api_key_exchange_secret(),algorithm='HS256')
    return {'Authorization':'Bearer '+token,'X-Tenant-ID':str(person['tenant_id'])}


async def prepared(plane,monkeypatch):
    client,maker=plane;person=await fixtures.account(maker);body=fixtures.payload()
    path=await fixtures.approved(client,person,body)
    result=await client.post(path+'/complete',headers=fixtures.headers(person));assert result.status_code==200,result.text
    device_id=uuid.UUID(result.json()['device_id'])
    async with maker() as s:
        device=await s.get(HypermeshDevice,device_id)
        device.sell_state='paused'
        device.path_b_state='green';device.last_path_b_at=datetime.now(UTC)
        await s.commit()
    monkeypatch.setattr(lab,'get_session_maker',lambda:maker)
    calls=[]
    async def current(request,tenant,subject,*,network):
        assert network=='hyperme.sh'
        calls.append((tenant,subject));assert tenant==person['tenant_id'] and subject==person['subject']
    monkeypatch.setattr(lab,'require_current_network_operator',current)
    client._transport.app.include_router(lab.router,prefix='/api/v1')
    url='/api/v1/hypermesh/host-certification/devices/'+str(device_id)+'/lab'
    change={'request_id':str(uuid.uuid4()),'expected_lab':False,'lab':True,'reason':'Declared isolated lab host'}
    return client,maker,person,device_id,url,change,calls


@pytest.mark.asyncio
async def test_concurrent_retry_records_one_atomic_designation_and_original_actor(plane,monkeypatch):
    client,maker,p,device_id,url,body,calls=await prepared(plane,monkeypatch)
    replies=await asyncio.gather(*(client.put(url,headers=admin_headers(p),json=body) for _ in range(2)))
    assert [r.status_code for r in replies]==[200,200],[r.text for r in replies]
    assert sorted(r.json()['changed'] for r in replies)==[False,True]
    assert len(calls)==2
    async with maker() as s:
        d=await s.get(HypermeshDevice,device_id)
        assert d.lab is True and d.sell_state=='paused' and d.path_b_state=='green' and d.enrolled
        receipt=await s.get(HypermeshLabHostDesignation,uuid.UUID(body['request_id']))
        assert receipt.actor_subject==p['subject'] and receipt.previous_lab is False and receipt.lab is True
        assert await s.scalar(select(func.count()).select_from(HypermeshLabHostDesignation).where(HypermeshLabHostDesignation.device_id==device_id))==1
    conflict=await client.put(url,headers=admin_headers(p),json=body|{'reason':'Different facts'})
    assert conflict.status_code==409
    stale=await client.put(url,headers=admin_headers(p),json=body|{'request_id':str(uuid.uuid4())})
    assert stale.status_code==409


@pytest.mark.asyncio
async def test_designation_allows_foreign_key_read_of_locked_device(plane, monkeypatch):
    _, maker, person, device_id, _, body, _ = await prepared(plane, monkeypatch)
    async with lab.transaction(person["tenant_id"]) as writer:
        result = await lab.change(
            writer, person["tenant_id"], device_id,
            lab.LabDesignation.model_validate(body), person["subject"],
        )
        assert result["changed"]
        async with maker() as reader:
            # The lock PostgreSQL takes to check a fleet alert's device FK.
            device = await reader.scalar(
                select(HypermeshDevice.id).where(HypermeshDevice.id == device_id)
                .with_for_update(read=True, key_share=True, nowait=True)
            )
            assert device == device_id


@pytest.mark.asyncio
async def test_pending_host_job_refuses_without_audit_or_flag_change(plane,monkeypatch):
    client,maker,p,device_id,url,body,_=await prepared(plane,monkeypatch)
    async with maker() as s:
        s.add(HypermeshJob(id=uuid.uuid4(),tenant_id=p['tenant_id'],device_id=device_id,kind='path_b',status='pending',created_at=datetime.now(UTC)))
        await s.commit()
    r=await client.put(url,headers=admin_headers(p),json=body);assert r.status_code==409,r.text
    async with maker() as s:
        assert (await s.get(HypermeshDevice,device_id)).lab is False
        assert await s.get(HypermeshLabHostDesignation,uuid.UUID(body['request_id'])) is None


@pytest.mark.asyncio
async def test_failure_after_flush_rolls_back_both_flag_and_audit(plane,monkeypatch):
    client,maker,p,device_id,url,body,_=await prepared(plane,monkeypatch)
    original=lab.change
    async def fail_after_flush(*a):
        await original(*a)
        from fastapi import HTTPException
        raise HTTPException(503,'injected commit boundary failure')
    monkeypatch.setattr(lab,'change',fail_after_flush)
    assert (await client.put(url,headers=admin_headers(p),json=body)).status_code==503
    async with maker() as s:
        assert (await s.get(HypermeshDevice,device_id)).lab is False
        assert await s.get(HypermeshLabHostDesignation,uuid.UUID(body['request_id'])) is None


@pytest.mark.asyncio
async def test_foreign_tenant_and_current_authority_loss_never_modify_host(plane,monkeypatch):
    client,maker,p,device_id,url,body,_=await prepared(plane,monkeypatch)
    other=await fixtures.account(maker)
    async def allow(*a,**kw):return None
    monkeypatch.setattr(lab,'require_current_network_operator',allow)
    assert (await client.put(url,headers=admin_headers(other),json=body)).status_code==404
    from fastapi import HTTPException
    async def revoked(*a,**kw):raise HTTPException(403,'Current authority revoked')
    monkeypatch.setattr(lab,'require_current_network_operator',revoked)
    assert (await client.put(url,headers=admin_headers(p),json=body)).status_code==403
    async with maker() as s:
        assert (await s.get(HypermeshDevice,device_id)).lab is False
        assert await s.get(HypermeshLabHostDesignation,uuid.UUID(body['request_id'])) is None


@pytest.mark.asyncio
async def test_receipt_cannot_be_rewritten_and_superseded_retry_refuses(plane,monkeypatch):
    client,maker,p,device_id,url,body,_=await prepared(plane,monkeypatch)
    assert (await client.put(url,headers=admin_headers(p),json=body)).status_code==200
    async with maker() as s:
        with pytest.raises(DBAPIError):
            await s.execute(update(HypermeshLabHostDesignation).where(HypermeshLabHostDesignation.id==uuid.UUID(body['request_id'])).values(reason='rewrite'))
        await s.rollback()
        with pytest.raises(DBAPIError):
            await s.execute(delete(HypermeshLabHostDesignation).where(HypermeshLabHostDesignation.id==uuid.UUID(body['request_id'])))
        await s.rollback()
    restore=body|{'request_id':str(uuid.uuid4()),'expected_lab':True,'lab':False,'reason':'Remove declared lab designation'}
    assert (await client.put(url,headers=admin_headers(p),json=restore)).status_code==200
    assert (await client.put(url,headers=admin_headers(p),json=body)).status_code==409
    again=body|{'request_id':str(uuid.uuid4()),'reason':'A later lab designation decision'}
    assert (await client.put(url,headers=admin_headers(p),json=again)).status_code==200
    assert (await client.put(url,headers=admin_headers(p),json=body)).status_code==409


@pytest.mark.asyncio
async def test_stale_device_snapshot_cannot_undo_or_restore_lab_authority(plane,monkeypatch,postgres_sync_url):
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore
    client,maker,p,device_id,url,body,_=await prepared(plane,monkeypatch)
    persist=SqlPersistSession.from_url(postgres_sync_url)
    try:
        store=HypermeshStore(persist=persist)
        old=store.devices_for(p['tenant_id'])[device_id]
        assert old.lab is False
        assert (await client.put(url,headers=admin_headers(p),json=body)).status_code==200
        async with maker() as session:
            host = await session.get(HypermeshDevice, device_id)
            host.required_certification_protocol = 'sustained-decode-v2'
            await session.commit()
        persist.upsert('devices',p['tenant_id'],device_id,old.model_dump())
        current=store.devices_for(p['tenant_id'])[device_id]
        assert current.lab is True
        assert current.required_certification_protocol == 'sustained-decode-v2'
        restore=body|{'request_id':str(uuid.uuid4()),'expected_lab':True,'lab':False,'reason':'Remove declared lab designation'}
        assert (await client.put(url,headers=admin_headers(p),json=restore)).status_code==200
        persist.upsert('devices',p['tenant_id'],device_id,current.model_dump())
        assert store.devices_for(p['tenant_id'])[device_id].lab is False
        async with maker() as session:
            assert await session.scalar(select(func.count()).select_from(HypermeshLabHostDesignation).where(HypermeshLabHostDesignation.device_id==device_id))==2
    finally:persist._engine.dispose()


@pytest.mark.asyncio
async def test_selling_holds_survive_sql_reads_snapshots_and_hydration(plane, monkeypatch, postgres_sync_url):
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    _, _, person, device_id, *_ = await prepared(plane, monkeypatch)
    tenant = person["tenant_id"]
    persist = SqlPersistSession.from_url(postgres_sync_url)
    try:
        store = HypermeshStore(persist)
        stale = store.devices_for(tenant)[device_id]
        persist.set_selling_hold(tenant, device_id, "leaser", True)
        persist.set_selling_hold(tenant, device_id, "admin", True)
        persist.upsert("devices", tenant, device_id, stale.model_dump())
        for leaser in (True, False):
            persist.set_selling_hold(tenant, device_id, "leaser", leaser)
            current = store.devices_for(tenant)[device_id]
            snapshot = persist.snapshot()["devices"][str(tenant)][str(device_id)]
            hydrated = HypermeshStore(persist).devices[tenant][device_id]
            assert snapshot["leaser_selling_hold"] is leaser and snapshot["admin_selling_hold"]
            for row in (current, hydrated):
                assert row.leaser_selling_hold is leaser and row.admin_selling_hold
    finally:
        persist._engine.dispose()
