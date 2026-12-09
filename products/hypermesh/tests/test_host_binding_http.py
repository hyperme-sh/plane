"""Real owner HTTP transactions: replay, auth failure and permission-free reservations."""
import asyncio
import uuid

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from controlplane_api.config import settings
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from controlplane_tenancy.tenant_membership import get_active_tenant_role_member
from hypermesh_service import host_binding_owner as owner

TOKEN = 'host-binding-test-credential-' + 'x' * 40


async def resolve(client, tenant, subject):
    response = await client.post(
        '/api/v1/hypermesh/internal/host-organization',
        headers={'X-Tenant-ID': str(tenant), 'X-Internal-Token': TOKEN},
        json={'tenant_id': str(tenant), 'subject': subject},
    )
    response.raise_for_status()
    body = response.json()
    assert body['tenant_id'] == str(tenant) and body['subject'] == subject
    return uuid.UUID(body['organization_id'])


@pytest_asyncio.fixture
async def plane(async_engine, monkeypatch):
    maker = async_sessionmaker(async_engine, expire_on_commit=False)
    tenant, other = uuid.uuid4(), uuid.uuid4()
    async with maker() as session:
        for tid in (tenant, other):
            await session.execute(text("INSERT INTO tenants(id,name,is_active) VALUES(:id,:name,true)"),
                {'id': tid, 'name': str(tid)})
        await session.commit()
    monkeypatch.setattr(settings, 'host_binding_internal_token', TOKEN)
    monkeypatch.setattr(owner, 'get_session_maker', lambda: maker)
    app = FastAPI()
    app.include_router(owner.router, prefix='/api/v1')
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url='http://owner.test') as client:
            yield maker, tenant, other, app, client
    finally:
        async with maker() as session:
            await session.execute(text("DELETE FROM tenants WHERE id IN (:a,:b)"), {'a': tenant, 'b': other})
            await session.commit()


@pytest.mark.asyncio
async def test_real_http_resolution_replay_identity_scope_and_owner_commit(plane):
    maker, tenant, other, _, client = plane
    ids = await asyncio.gather(*(resolve(client, tenant, 'immutable-subject') for _ in range(6)))
    assert len(set(ids)) == 1
    assert await resolve(client, tenant, 'another-subject') != ids[0]
    assert await resolve(client, other, 'immutable-subject') != ids[0]
    async with maker() as session:
        assert await session.scalar(text("SELECT count(*) FROM host_organization_bindings WHERE tenant_id=:tenant AND keycloak_sub='immutable-subject'"), {'tenant': tenant}) == 1
        assert await session.scalar(text("SELECT legal_name FROM organizations WHERE id=:id"), {'id': ids[0]}) == f'Host {ids[0]}'


@pytest.mark.asyncio
async def test_reservation_does_not_grant_host_authority(plane):
    from hypermesh_service.host_registration import owner as registration_owner

    maker, tenant, _, _, client = plane
    subject = 'reserved-subject'
    saved = await resolve(client, tenant, subject)
    async with maker() as observer:
        await set_current_tenant_id_guc(observer, tenant)
        assert await get_active_tenant_role_member(
            observer, tenant, keycloak_sub=subject, role='host',
        ) is None
        with pytest.raises(HTTPException) as refusal:
            await registration_owner(observer, tenant, {'sub': subject, 'email': 'host@example.com'})
        assert refusal.value.status_code == 403
    assert await resolve(client, tenant, subject) == saved


@pytest.mark.asyncio
async def test_owner_reply_loss_recovers_the_committed_binding(plane):
    maker, tenant, _, app, good = plane

    class LostReply(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            response = await httpx.ASGITransport(app=app).handle_async_request(request)
            await response.aclose()
            raise httpx.ReadTimeout('reply lost')

    subject = 'lost-reply'
    async with httpx.AsyncClient(transport=LostReply(), base_url='http://owner.test') as client:
        with pytest.raises(httpx.ReadTimeout):
            await resolve(client, tenant, subject)
    async with maker() as observer:
        await set_current_tenant_id_guc(observer, tenant)
        saved = await observer.scalar(
            text("SELECT organization_id FROM host_organization_bindings "
                 "WHERE tenant_id=:tenant AND keycloak_sub=:subject"),
            {'tenant': tenant, 'subject': subject},
        )
    assert saved is not None
    assert await resolve(good, tenant, subject) == saved


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['credential', 'tenant', 'subject', 'organization'])
async def test_owner_rejects_wrong_credential_scope_or_extra_fields(plane, failure):
    _, tenant, other, app, _ = plane
    headers = {'X-Tenant-ID': str(tenant), 'X-Internal-Token': TOKEN}
    body = {'tenant_id': str(tenant), 'subject': 'verified-subject'}
    want = 422
    if failure == 'credential': headers['X-Internal-Token'] = 'wrong'; want = 401
    if failure == 'tenant': body['tenant_id'] = str(other); want = 403
    if failure == 'subject': body['subject'] = '  '
    if failure == 'organization': body['organization_id'] = str(uuid.uuid4())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://owner.test') as client:
        response = await client.post('/api/v1/hypermesh/internal/host-organization', headers=headers, json=body)
        assert response.status_code == want, response.text


@pytest.mark.asyncio
async def test_owner_binding_failure_rolls_back_organization_together(plane, monkeypatch):
    maker, tenant, _, app, _ = plane
    async def fail_binding(*args):
        raise RuntimeError('private SQL diagnostic')
    monkeypatch.setattr(owner, 'bind_organization', fail_binding)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url='http://owner.test') as client:
        response = await client.post('/api/v1/hypermesh/internal/host-organization', headers={'X-Tenant-ID': str(tenant), 'X-Internal-Token': TOKEN}, json={'tenant_id': str(tenant), 'subject': 'failure'})
        assert response.status_code == 500
    async with maker() as session:
        assert await session.scalar(text("SELECT count(*) FROM organizations WHERE tenant_id=:tenant"), {'tenant': tenant}) == 0
        assert await session.scalar(text("SELECT count(*) FROM host_organization_bindings WHERE tenant_id=:tenant"), {'tenant': tenant}) == 0


@pytest.mark.asyncio
async def test_owner_route_is_mounted_with_production_database_middleware(plane, monkeypatch):
    maker, tenant, _, _, _ = plane
    from hypermesh_service import middleware
    from hypermesh_service.app import create_app
    monkeypatch.setattr(middleware, 'get_session_maker', lambda: maker)
    app = create_app(enable_db_middleware=True)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url='http://owner.test',
    ) as client:
        reserved = await resolve(client, tenant, 'production-route')
        assert await resolve(client, tenant, 'production-route') == reserved


@pytest.mark.asyncio
async def test_scoped_binding_uses_current_configured_org_without_foreign_directory(plane,monkeypatch):
    from types import SimpleNamespace
    from hypermesh_service import host_organization_authority
    maker,tenant,_,_,client=plane;organization=uuid.uuid4()
    # The historical test harness has a foreign FK; provision its existing
    # directory fixture, then prove the consumer never reads or creates it.
    async with maker() as db,db.begin():
        await db.execute(text("INSERT INTO organizations(id,tenant_id,legal_name) VALUES(:org,:tenant,'Configured fixture')"),{'org':organization,'tenant':tenant})
    monkeypatch.setenv('USER_SCOPED_AUTHORITY_REQUIRED','1')
    async def configured(tid,subject):
        assert tid==tenant and subject=='canonical-owner'
        return SimpleNamespace(organization_id=organization)
    async def foreign_read(*args,**kwargs):
        raise AssertionError('Scoped binding must not query a foreign directory')
    monkeypatch.setattr(host_organization_authority,'resolve',configured)
    monkeypatch.setattr(owner,'relation_present',foreign_read)
    monkeypatch.setattr(owner,'tenant_is_active',foreign_read)
    assert await resolve(client, tenant,'canonical-owner')==organization
    assert await resolve(client, tenant,'canonical-owner')==organization
    async def revoked(*args):raise HTTPException(403,'Configured membership revoked')
    monkeypatch.setattr(host_organization_authority,'resolve',revoked)
    with pytest.raises(httpx.HTTPStatusError) as error:
        await resolve(client, tenant, 'canonical-owner')
    assert error.value.response.status_code == 403
    async with maker() as db:
        assert await db.scalar(text('SELECT count(*) FROM organizations WHERE tenant_id=:tenant'),{'tenant':tenant})==1
        assert await db.scalar(text('SELECT count(*) FROM host_organization_bindings WHERE tenant_id=:tenant'),{'tenant':tenant})==1
