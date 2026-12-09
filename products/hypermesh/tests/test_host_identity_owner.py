"""An isolated Plane delegates fresh identity facts without foreign SQL grants."""
from datetime import UTC,datetime
import ssl
import uuid

import httpx
import pytest
from fastapi import HTTPException
from hypermesh_service import identity_authority as authority

pytestmark = pytest.mark.usefixtures("real_host_authority")

class NoForeignSQL:
    async def scalar(self,*args,**kwargs):raise AssertionError('Remote authority attempted local SQL')

@pytest.fixture
def peer(monkeypatch,tmp_path):
    key=tmp_path/'key';key.write_text('a'*64);key.chmod(0o600)
    monkeypatch.setenv('HOST_IDENTITY_OWNER_URL','https://user-owner.test')
    monkeypatch.setenv('HOST_IDENTITY_OWNER_TOKEN_FILE',str(key))
    seen=[];overrides={}
    class Client:
        def __init__(self,**kwargs):
            assert kwargs['follow_redirects'] is False and kwargs['trust_env'] is False
            assert kwargs['verify'].check_hostname
            assert kwargs['verify'].verify_mode == ssl.CERT_REQUIRED
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def post(self,url,**kwargs):
            body=kwargs['json'];seen.append(body)
            assert url=='https://user-owner.test/api/v1/internal/host-authority'
            assert kwargs['headers']=={'Authorization':'Bearer '+'a'*64,'X-Tenant-ID':body['tenant_id']}
            result={'version':1,'request_id':body['request_id'],'tenant_id':body['tenant_id'],
                    'operation':body['operation'],'observed_at':datetime.now(UTC).isoformat(),
                    'active':True,'member':None,'banned':False}
            if body['operation']=='member':
                result['member']={'id':str(uuid.uuid4()),'email':'host@example.invalid','is_active':True,
                    'keycloak_sub':body['subject'],'group_ids':[str(uuid.uuid4())],'host_group':True}
            result.update(overrides)
            if overrides.get('_missing'):
                result.pop('_missing');result.pop(overrides['_missing'])
            return httpx.Response(overrides.get('_status',200),json=result,
                                  request=httpx.Request('POST',url))
    monkeypatch.setattr(authority.httpx,'AsyncClient',Client)
    return seen,overrides,key

async def test_machine_tenant_status_requires_no_interactive_subject(peer):
    tenant=uuid.uuid4();seen,values,_=peer
    assert await authority.tenant_is_active(NoForeignSQL(),tenant) is True
    values['active']=False;assert await authority.tenant_is_active(NoForeignSQL(),tenant) is False
    values['active']=None;assert await authority.tenant_is_active(NoForeignSQL(),tenant) is None
    assert len({body['request_id'] for body in seen})==3

async def test_membership_preserves_native_group_ids_and_subject(peer):
    tenant=uuid.uuid4();seen,values,_=peer
    member=await authority.load_host_member(NoForeignSQL(),tenant,keycloak_sub='verified:subject')
    assert member.keycloak_sub=='verified:subject' and member.host_group and len(member.group_ids)==1
    assert seen[0]['subject']=='verified:subject'
    values['member']=None
    assert await authority.load_host_member(NoForeignSQL(),tenant,keycloak_sub='revoked') is None
    with pytest.raises(HTTPException) as error:await authority.load_host_member(NoForeignSQL(),tenant,email='unbound@example.invalid')
    assert error.value.status_code==503

async def test_ban_predicate_keeps_every_native_subject_scope(peer):
    tenant=uuid.uuid4();seen,values,_=peer
    ids=[uuid.uuid4() for _ in range(3)]
    assert await authority.subject_banned(NoForeignSQL(),tenant,users=ids[:1],groups=ids[1:2],devices=ids[2:]) is False
    assert [seen[0][key] for key in ['users','groups','devices']]==[[str(i)] for i in ids]
    values['banned']=True;assert await authority.subject_banned(NoForeignSQL(),tenant,devices=ids[2:]) is True

@pytest.mark.parametrize("origin", ["http://user-owner.test", "https://user-owner.test/path"])
async def test_ban_lookup_rejects_unverified_origin_before_sending_credential(peer, monkeypatch, origin):
    seen, _, _ = peer
    monkeypatch.setenv("HOST_IDENTITY_OWNER_URL", origin)
    with pytest.raises(HTTPException) as error:
        await authority.subject_banned(NoForeignSQL(), uuid.uuid4(), devices=[uuid.uuid4()])
    assert error.value.status_code == 503
    assert seen == []

@pytest.mark.parametrize('change',[{'version':2},{'request_id':str(uuid.uuid4())},{'tenant_id':str(uuid.uuid4())},
    {'operation':'bans'},{'active':'true'},{'observed_at':'not-a-time'},{'_missing':'active'},
    {'unexpected':'grant'},{'_status':401},{'_status':403},{'_status':500}])
async def test_wrong_or_unavailable_authority_fails_closed(peer,change):
    _,values,_=peer;values.update(change)
    with pytest.raises(HTTPException) as error:await authority.tenant_is_active(NoForeignSQL(),uuid.uuid4())
    assert error.value.status_code==503

async def test_partial_or_missing_purpose_configuration_never_falls_back(peer,monkeypatch):
    _,_,key=peer;key.unlink()
    with pytest.raises(HTTPException) as error:await authority.tenant_is_active(NoForeignSQL(),uuid.uuid4())
    assert error.value.status_code==503
    monkeypatch.delenv('HOST_IDENTITY_OWNER_URL')
    with pytest.raises(HTTPException) as error:await authority.subject_banned(NoForeignSQL(),uuid.uuid4(),devices=[uuid.uuid4()])
    assert error.value.status_code==503

async def test_leftover_public_identity_tables_do_not_become_plane_authority(async_engine,db_async_url,monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.engine import make_url
    from sqlalchemy.ext.asyncio import create_async_engine,async_sessionmaker
    for key in ['HOST_IDENTITY_OWNER_URL','HOST_IDENTITY_OWNER_TOKEN_FILE','IDENTITY_OWNER_URL','IDENTITY_OWNER_TOKEN']:
        monkeypatch.delenv(key,raising=False)
    name='plane_identity_'+uuid.uuid4().hex;password=uuid.uuid4().hex
    async with async_engine.begin() as db:
        await db.execute(text(f'CREATE ROLE "{name}" LOGIN PASSWORD \'{password}\' NOSUPERUSER NOBYPASSRLS'))
        await db.execute(text(f'CREATE SCHEMA "{name}" AUTHORIZATION "{name}"'))
        await db.execute(text(f'ALTER ROLE "{name}" SET search_path TO "{name}",public'))
    engine=create_async_engine(make_url(db_async_url).set(username=name,password=password))
    try:
        async with async_sessionmaker(engine)() as session:
            assert await session.scalar(text("SELECT to_regclass('users')")) is not None
            assert await session.scalar(text("SELECT has_table_privilege(current_user,'public.users','SELECT')")) is False
            # These must refuse missing HTTP authority, without a foreign SELECT
            # or a SQL privilege exception merely because public rows still exist.
            checks=[authority.tenant_is_active(session,uuid.uuid4()),
                    authority.load_host_member(session,uuid.uuid4(),keycloak_sub='verified'),
                    authority.subject_banned(session,uuid.uuid4(),devices=[uuid.uuid4()])]
            for check in checks:
                with pytest.raises(HTTPException) as error:await check
                assert error.value.status_code==503
            assert await authority.relation_present(session,'organizations') is False
    finally:
        await engine.dispose()
        async with async_engine.begin() as db:
            await db.execute(text(f'DROP SCHEMA "{name}" CASCADE'))
            await db.execute(text(f'DROP ROLE "{name}"'))
