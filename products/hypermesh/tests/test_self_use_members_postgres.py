"""Durable owner grants never confer host administration or trust token claims."""
import uuid

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker

from controlplane_db.models import User
from hypermesh_service import self_use
from hypermesh_service.models import HostOrganizationBinding, HypermeshSelfUseMember
from test_host_registration_postgres import account, headers, durable_owner_lookup


@pytest.fixture
async def membership_plane(async_engine, monkeypatch):
    maker = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr(self_use, 'get_session_maker', lambda: maker)
    app = FastAPI()
    app.include_router(self_use.router, prefix='/api/v1')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='https://plane.test') as client:
        yield client, maker


@pytest.mark.asyncio
async def test_owner_grants_member_revoke_and_inactive_identity_fail_closed(membership_plane):
    client, maker = membership_plane
    owner = await account(maker)
    colleague = await account(maker, tenant_id=owner['tenant_id'])
    # An ordinary tenant member has no host owner binding and gains no host writes.
    async with maker() as session:
        await session.execute(delete(HostOrganizationBinding).where(HostOrganizationBinding.keycloak_sub == colleague['subject']))
        await session.commit()
    claims = {'sub':colleague['subject'], 'email':colleague['email']}
    with pytest.raises(HTTPException) as absent:
        await self_use.member_organization(owner['tenant_id'], claims, owner['org_id'])
    assert absent.value.status_code == 403
    path = '/api/v1/hypermesh/self-use-members/' + colleague['subject']
    response = await client.put(path, headers=headers(owner))
    assert response.status_code == 204, response.text
    assert (await client.put(path, headers=headers(owner))).status_code == 204
    listed = await client.get('/api/v1/hypermesh/self-use-members', headers=headers(owner))
    assert listed.json() == [colleague['subject']]
    assert await self_use.member_organization(owner['tenant_id'], claims, owner['org_id']) == owner['org_id']
    with pytest.raises(HTTPException):
        await self_use.member_organization(owner['tenant_id'], claims, uuid.uuid4())
    # Grants must belong to the current owner, and require explicit reapproval.
    async with maker() as session:
        await session.execute(update(HypermeshSelfUseMember).where(
            HypermeshSelfUseMember.tenant_id == owner['tenant_id'],
            HypermeshSelfUseMember.host_org_id == owner['org_id']).values(granted_by=uuid.uuid4()))
        await session.commit()
    with pytest.raises(HTTPException):
        await self_use.member_organization(owner['tenant_id'], claims, owner['org_id'])
    assert (await client.put(path, headers=headers(owner))).status_code == 204
    assert await self_use.member_organization(owner['tenant_id'], claims, owner['org_id']) == owner['org_id']
    # A member cannot delegate organization membership.
    assert (await client.put(path, headers=headers(colleague))).status_code == 403
    async with maker() as session:
        await session.execute(update(User).where(User.id == colleague['member_id']).values(is_active=False))
        await session.commit()
    with pytest.raises(HTTPException):
        await self_use.member_organization(owner['tenant_id'], claims, owner['org_id'])
    async with maker() as session:
        await session.execute(update(User).where(User.id == colleague['member_id']).values(is_active=True))
        await session.commit()
    assert (await client.delete(path, headers=headers(owner))).status_code == 204
    with pytest.raises(HTTPException):
        await self_use.member_organization(owner['tenant_id'], claims, owner['org_id'])


@pytest.mark.asyncio
async def test_grants_require_exact_subject_and_same_active_tenant(membership_plane):
    client, maker = membership_plane
    owner = await account(maker)
    outsider = await account(maker)
    response = await client.put('/api/v1/hypermesh/self-use-members/'+outsider['subject'], headers=headers(owner))
    assert response.status_code == 403
    impostor = {'sub':str(uuid.uuid4()), 'email':owner['email']}
    with pytest.raises(HTTPException):
        await self_use.member_organization(owner['tenant_id'], impostor, owner['org_id'])
    assert await self_use.member_organization(owner['tenant_id'], {'sub':owner['subject'], 'email':owner['email']}, owner['org_id']) == owner['org_id']


@pytest.mark.asyncio
async def test_database_prevents_self_use_mode_change_charges_and_extensions(async_engine):
    from hypermesh_service.domain.models import Lease
    from hypermesh_service.models import HypermeshLease
    from hypermesh_service.persist import _sql_row, dump_for_persist
    from datetime import UTC, datetime
    from sqlalchemy.exc import DBAPIError
    maker = async_sessionmaker(async_engine, expire_on_commit=False)
    owner = await account(maker)
    lease = Lease(id=uuid.uuid4(), tenant_id=owner['tenant_id'], kind='p1_hardware', class_id='agx-large',
        status='offered', renter_user_id=uuid.UUID(owner['subject']), reserved_hours=1, created_at=datetime.now(UTC), self_use=True)
    async with maker() as session:
        data = _sql_row('leases', dump_for_persist(lease))
        data['created_at'] = lease.created_at
        session.add(HypermeshLease(**data))
        await session.commit()
    for values in ({'self_use':False}, {'gross_cents':1}, {'billing_record_id':uuid.uuid4()},
                   {'reserved_hours':2}, {'payment_test_credit_available':True}, {'purpose':'ir'}):
        async with maker() as session:
            with pytest.raises(DBAPIError):
                await session.execute(update(HypermeshLease).where(HypermeshLease.id == lease.id).values(**values))
                await session.commit()
            await session.rollback()


def test_host_lock_rechecks_existing_commitments_before_self_use_commit(migrated_postgres):
    from datetime import UTC, datetime
    from hypermesh_service.domain.models import Device, PathAAttest, Lease
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore
    from test_lease_heartbeat_loss_postgres import _tenant
    tenant = _tenant(migrated_postgres)
    first = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    second = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    now = datetime.now(UTC)
    org = uuid.uuid4()
    device = Device(id=uuid.uuid4(), tenant_id=tenant, host_org_id=org, class_id='agx-large',
        serial=str(uuid.uuid4()), path_a=PathAAttest(sku='test', vendor='test', module='test', identity='synthetic'),
        enrolled=True, created_at=now)
    first.devices_for(tenant)[device.id] = device
    claim = Lease(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id, host_org_id=org,
        class_id='agx-large', kind='p1_hardware', status='offered', renter_user_id=uuid.uuid4(),
        self_use=True, reserved_hours=1, created_at=now)
    assert first.add_lease_unless_lab_reserved(claim)
    paid = claim.model_copy(update={'id':uuid.uuid4(), 'self_use':False, 'status':'paid',
        'billing_record_id':uuid.uuid4(), 'gross_cents':100})
    second.leases_for(tenant)[paid.id] = paid  # Competing settlement on another replica.
    committed = claim.model_copy(update={'status':'paid', 'contract_id':uuid.uuid4(), 'gross_cents':0})
    assert not first.add_lease_unless_lab_reserved(committed, expected_created_at=claim.created_at)
    assert str(second.leases_for(tenant)[paid.id].status) == 'paid'
