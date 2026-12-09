"""Trusted closure input and reference-safe model deletion after ninety days."""
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from hypermesh_service.models import HypermeshJob, HypermeshLease, HypermeshModelOwnerClosure, HypermeshModelRevision
from hypermesh_service.private_models import operations
from test_private_model_operations_postgres import lifecycle as lifecycle, INTERNAL, TOKEN
from test_private_renter_postgres import placement as placement, attach
from test_private_validation_postgres import lab as lab
from test_private_model_upload_postgres import plane as plane, BASE, account, created, payload

pytestmark = pytest.mark.integration


async def owner(lifecycle):
    client, maker, headers, tenant, revision, *_ = lifecycle[0]
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        return row.owner_sub


async def close(lifecycle, days=90, *, headers=TOKEN):
    client, _, _, tenant, *_ = lifecycle[0]
    body = {'owner_sub': await owner(lifecycle),
            'closed_at': (datetime.now(UTC)-timedelta(days=days)).isoformat(),
            'reason': 'Verified operator account closure'}
    result = await client.post(INTERNAL+'/owner-closure', headers=headers,
                              params={'tenant_id':str(tenant)}, json=body)
    return result, body


async def reconcile(lifecycle):
    client, _, _, tenant, *_ = lifecycle[0]
    result = await client.post(INTERNAL+'/reconcile', headers=TOKEN, params={'tenant_id':str(tenant)})
    assert result.status_code == 200, result.text


async def test_closure_requires_operations_scope_and_is_durable_idempotent(lifecycle):
    client, maker, headers, tenant, *_ = lifecycle[0]
    assert (await close(lifecycle, headers=headers))[0].status_code == 401
    result, body = await close(lifecycle)
    assert result.status_code == 200, result.text
    assert result.headers['Cache-Control'] == 'no-store'
    params = {'tenant_id':str(tenant)}
    replay = await client.post(INTERNAL+'/owner-closure', headers=TOKEN, params=params, json=body)
    assert replay.json() == result.json()
    changed = await client.post(INTERNAL+'/owner-closure', headers=TOKEN, params=params,
                                json=body | {'closed_at':(datetime.now(UTC)-timedelta(days=1)).isoformat()})
    assert changed.status_code == 409
    async with maker() as session:
        row = await session.get(HypermeshModelOwnerClosure, (tenant, body['owner_sub']))
        assert row.closed_at == datetime.fromisoformat(body['closed_at'])
    status = await client.get(INTERNAL+'/owner-closure', headers=TOKEN,
                             params=params | {'owner_sub':body['owner_sub']})
    assert status.json() == result.json()
    assert (await client.get(INTERNAL+'/owner-closure', headers=TOKEN,
        params={'tenant_id':str(uuid.uuid4()),'owner_sub':body['owner_sub']})).status_code == 404
    assert (await client.post(BASE, headers=headers, json=payload())).status_code == 409


@pytest.mark.parametrize('days,deleted', [(89,False),(90,True),(91,True)])
async def test_closure_boundary_schedules_every_owner_revision_without_extra_month(lifecycle, days, deleted):
    client, maker, headers, tenant, revision, *_ = lifecycle[0]
    extra = uuid.UUID(await created(client, headers))
    result, _ = await close(lifecycle, days)
    assert result.status_code == 200
    await reconcile(lifecycle)
    async with maker() as session:
        for identifier in (revision, extra):
            row = await session.get(HypermeshModelRevision, identifier)
            assert (row.state == 'deleting') is deleted
            if deleted:
                assert row.retain_until < datetime.now(UTC)+timedelta(days=2)
                assert any(entry['action']=='delete_requested' and entry['reason']=='account_closed_90_days'
                           for entry in row.lifecycle_audit)
        row = await session.get(HypermeshModelRevision, revision)
        before = (row.lifecycle_audit, row.delete_requested_at, row.retain_until)
    await reconcile(lifecycle)
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        assert (row.lifecycle_audit, row.delete_requested_at, row.retain_until) == before


@pytest.mark.parametrize('status', ['offered','paid','starting','active','suspended'])
async def test_existing_commitment_is_not_stopped_for_account_retention(lifecycle, monkeypatch, status):
    await attach(lifecycle)
    client, maker, _, tenant, revision, *_ = lifecycle[0]
    lease_id = lifecycle[2]
    async with maker() as session:
        (await session.get(HypermeshLease, lease_id)).status = status
        await session.commit()
    assert (await close(lifecycle))[0].status_code == 200
    # Preserve the existing runtime authority so this test isolates retention.
    async def allowed(*args, **kwargs): return None
    from hypermesh_service.private_models import renter
    monkeypatch.setattr(renter, 'approved', allowed)
    async def authorities(tenant, scopes): return [True]*len(scopes)
    monkeypatch.setattr(operations, 'reconciliation_authorities', authorities)
    await reconcile(lifecycle)
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        assert row.state == 'sealed' and row.delete_requested_at is None
        assert not list(await session.scalars(select(HypermeshJob).where(
            HypermeshJob.tenant_id==tenant, HypermeshJob.kind.in_(('lease_stop','model_evict')))))
        (await session.get(HypermeshLease, lease_id)).status = 'ended'
        await session.commit()
    await reconcile(lifecycle)
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        assert row.state == 'deleting'
        assert list(await session.scalars(select(HypermeshJob).where(
            HypermeshJob.tenant_id==tenant, HypermeshJob.kind=='model_evict')))


async def test_hold_and_other_owner_preserved(lifecycle):
    client, maker, _, tenant, revision, *_ = lifecycle[0]
    other_headers, _, _, _ = await account(maker, tenant)
    other = uuid.UUID(await created(client, other_headers))
    async with maker() as session:
        (await session.get(HypermeshModelRevision, revision)).retention_hold = True
        await session.commit()
    assert (await close(lifecycle))[0].status_code == 200
    await reconcile(lifecycle)
    async with maker() as session:
        assert (await session.get(HypermeshModelRevision, other)).delete_requested_at is None
        assert (await session.get(HypermeshModelRevision, revision)).delete_requested_at is None
    params={'tenant_id':str(tenant)}
    assert (await client.post(f'{INTERNAL}/{revision}/retention', headers=TOKEN, params=params,
                             json={'hold':False,'reason':'Preservation released'})).status_code==200
    await reconcile(lifecycle)
    async with maker() as session:
        assert (await session.get(HypermeshModelRevision, revision)).state=='deleting'


@pytest.mark.parametrize('date', ['2020-01-01T00:00:00', '2999-01-01T00:00:00+00:00'])
async def test_invalid_closure_time_creates_no_record(lifecycle,date):
    client, maker, _, tenant, *_ = lifecycle[0]
    subject=await owner(lifecycle)
    result=await client.post(INTERNAL+'/owner-closure', headers=TOKEN, params={'tenant_id':str(tenant)},
                            json={'owner_sub':subject,'closed_at':date,'reason':'Closure'})
    assert result.status_code==422
    async with maker() as session:
        assert await session.get(HypermeshModelOwnerClosure,(tenant,subject)) is None


async def test_closure_before_first_upload_keeps_a_durable_owner_fence(lifecycle):
    client, maker, _, tenant, *_ = lifecycle[0]
    headers, _, subject, _ = await account(maker, tenant)
    result=await client.post(INTERNAL+'/owner-closure', headers=TOKEN,
        params={'tenant_id':str(tenant)}, json={'owner_sub':subject,
        'closed_at':datetime.now(UTC).isoformat(),'reason':'Verified account closure'})
    assert result.status_code==200
    assert (await client.post(BASE,headers=headers,json=payload())).status_code==409


async def test_closed_unsealed_upload_can_clean_staged_bytes_after_grants_expire(lifecycle):
    client,maker,headers,tenant,*_=lifecycle[0]
    revision=uuid.UUID(await created(client,headers))
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        row.created_at-=timedelta(days=3)
        row.expires_at=datetime.now(UTC)-timedelta(days=2)
        await session.commit()
    assert (await close(lifecycle))[0].status_code==200
    await reconcile(lifecycle)
    result=await client.post(INTERNAL+'/cleanup-claim',headers=TOKEN,json={
        'tenant_id':str(tenant),'revision_id':str(revision),'index':0,'version_id':None,
        'created_at':(datetime.now(UTC)-timedelta(days=3)).isoformat()})
    assert result.status_code==200 and result.json()['allowed']
    assert result.json()['path']==f'uploads/{tenant}/{revision}/0000'


async def test_account_retention_hold_does_not_stop_retrying_old_revocation_jobs(lifecycle):
    client,maker,headers,tenant,revision,*_=lifecycle[0]
    assert (await client.post(f'{BASE}/{revision}/revoke',headers=headers,json={'reason':'Owner revoked'})).status_code==200
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        row.retention_hold=True
        for job in await session.scalars(select(HypermeshJob).where(HypermeshJob.tenant_id==tenant,HypermeshJob.kind=='model_evict')):
            job.status='failed'
        await session.commit()
    assert (await close(lifecycle))[0].status_code==200
    await reconcile(lifecycle)
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        assert row.state=='revoked' and row.delete_requested_at is None
        jobs=list(await session.scalars(select(HypermeshJob).where(HypermeshJob.tenant_id==tenant,HypermeshJob.kind=='model_evict')))
        assert jobs and all(job.status=='pending' for job in jobs)


@pytest.mark.parametrize('age,deleted,noticed', [(334,False,False),(335,False,True),(365,True,True)])
async def test_inactivity_clock_and_notice_are_durable(lifecycle,age,deleted,noticed):
    client,maker,headers,tenant,revision,*_=lifecycle[0]
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        row.created_at=row.sealed_at=datetime.now(UTC)-timedelta(days=age,seconds=1)
        row.expires_at=row.created_at+timedelta(hours=24)
        await session.commit()
    await reconcile(lifecycle)
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        assert (row.state=='deleting') is deleted
        assert (row.inactivity_notice_at is not None) is noticed
        assert row.inactivity_delete_after==row.sealed_at+timedelta(days=365)
        deadline=row.inactivity_delete_after
        notice=row.inactivity_notice_at
    visible=await client.get(f'{BASE}/{revision}',headers=headers)
    assert visible.status_code==200
    assert datetime.fromisoformat(visible.json()['inactivity_delete_after'])==deadline
    await reconcile(lifecycle)
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        assert row.inactivity_delete_after==deadline and row.inactivity_notice_at==notice


async def test_recent_execution_resets_notice_without_renewing_closed_account(lifecycle,monkeypatch):
    await attach(lifecycle)
    client,maker,headers,tenant,revision,*_=lifecycle[0]
    now=datetime.now(UTC)
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        row.created_at=row.sealed_at=now-timedelta(days=400)
        row.inactivity_anchor_at=row.sealed_at
        row.inactivity_notice_at=now-timedelta(days=40)
        lease=await session.get(HypermeshLease,lifecycle[2])
        lease.status='ended';lease.activated_at=now-timedelta(days=2);lease.ended_at=now-timedelta(days=1)
        await session.commit()
    await reconcile(lifecycle)
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        assert row.state=='sealed' and row.inactivity_notice_at is None
        assert row.inactivity_anchor_at==now-timedelta(days=1)
    assert (await close(lifecycle))[0].status_code==200
    await reconcile(lifecycle)
    async with maker() as session:
        assert (await session.get(HypermeshModelRevision,revision)).state=='deleting'


async def test_abandoned_unpaid_offer_cannot_extend_inactivity(lifecycle):
    await attach(lifecycle)
    client,maker,headers,tenant,revision,*_=lifecycle[0]
    async with maker() as session:
        row=await session.get(HypermeshModelRevision,revision)
        row.created_at=row.sealed_at=datetime.now(UTC)-timedelta(days=400)
        lease=await session.get(HypermeshLease,lifecycle[2])
        lease.status='offered';lease.created_at=datetime.now(UTC)-timedelta(days=2)
        await session.commit()
    await reconcile(lifecycle)
    async with maker() as session:
        assert (await session.get(HypermeshModelRevision,revision)).state=='deleting'
