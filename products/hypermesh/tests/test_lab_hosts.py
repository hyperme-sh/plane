"""Lab role is explicit network authority, never an enrollment/benchmark side effect."""
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import uuid

from fastapi import FastAPI, HTTPException
import httpx
import pytest
from pydantic import ValidationError
from starlette.requests import Request
from hypermesh_service import lab_hosts as lab

TENANT=uuid.uuid4();SUBJECT=str(uuid.uuid4())


def claims():
    return {'sub':SUBJECT,'tenant_id':str(TENANT),'scope_kind':'network','scope_version':1,'network_id':'hyperme.sh',
            'organization_id':None,'realm_access':{'roles':['network:admin']},'azp':'controlplane-frontend','amr':['pwd']}


def request():return Request({'type':'http','headers':[(b'authorization',b'Bearer verified-session')]})


def device():
    return SimpleNamespace(enrolled=True,archived_at=None,sell_state='paused',
        role='host',host_type='model',loaded_instance_state='none',loaded_catalog_id=None,path_b_state='green',
        class_id='nx-volume',path_a={'intake_result':'accepted'},observed_environment_hash='a'*64,certified_environment_hash='a'*64,last_path_b_at=datetime.now(UTC))


def test_only_interactive_scoped_network_admin_can_designate(monkeypatch):
    monkeypatch.setattr(lab,'require_tenant_id',lambda r:TENANT)
    value=claims();monkeypatch.setattr(lab,'_tenant_session_claims',lambda t:value)
    assert lab.network_admin(request())==(TENANT,SUBJECT)
    mutations=[lambda c:c.update(scope_kind='organization'),lambda c:c.update(organization_id=str(uuid.uuid4())),
        lambda c:c.update(azp='native-client'),lambda c:c.update(account_type='service'),
        lambda c:c.update(amr=[]),lambda c:c.update(amr=[{}]),lambda c:c.update(realm_access=None),
        lambda c:c.update(realm_access={'roles':['org:admin']}),lambda c:c.update(tenant_id=str(uuid.uuid4())),
        lambda c:c.update(scope_kind='individual'),lambda c:c.update(network_id='s3r.ch'),lambda c:c.update(scope_version=0)]
    for mutate in mutations:
        value=claims();mutate(value)
        with pytest.raises(HTTPException) as error:lab.network_admin(request())
        assert error.value.status_code==403
    value=None
    with pytest.raises(HTTPException):lab.network_admin(request())


@pytest.mark.parametrize("selling_state", ["selling", "paused"])
@pytest.mark.parametrize("desired", [True, False])
def test_idle_lab_designation_preserves_owner_selling_preference(selling_state, desired):
    host = device()
    host.sell_state = selling_state
    lab.idle_host(host, desired)
    assert host.sell_state == selling_state


def test_lab_role_does_not_replace_measured_host_certification():
    lab.idle_host(device(),True)
    older = device()
    older.last_path_b_at -= timedelta(days=30)
    lab.idle_host(older, True)
    for field,value in [('enrolled',False),('archived_at',datetime.now(UTC)),('sell_state','draining'),('owner_close_requested_at',datetime.now(UTC)),
                        ('role','gateway'),('host_type','supervisor'),('loaded_instance_state','loaded'),
                        ('loaded_catalog_id','model'),('path_b_state','never-run'),('certified_environment_hash','b'*64)]:
        current=device();setattr(current,field,value)
        with pytest.raises(HTTPException) as error:lab.idle_host(current,True)
        assert error.value.status_code==409


@pytest.mark.asyncio
async def test_current_user_refusal_precedes_any_transaction(monkeypatch):
    monkeypatch.setattr(lab,'network_admin',lambda r:(TENANT,SUBJECT))
    async def denied(*a,**kw):raise HTTPException(403,'Current User authority refused')
    monkeypatch.setattr(lab,'require_current_network_operator',denied)
    def no_transaction(*a):raise AssertionError('Authority refusal opened a transaction')
    monkeypatch.setattr(lab,'transaction',no_transaction)
    app=FastAPI();app.include_router(lab.router,prefix='/api/v1')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://plane.test') as c:
        r=await c.put('/api/v1/hypermesh/host-certification/devices/'+str(uuid.uuid4())+'/lab',json={
            'request_id':str(uuid.uuid4()),'expected_lab':False,'lab':True,'reason':'declare lab host'})
    assert r.status_code==403


def test_body_is_strict_and_has_no_identity_or_measurement_override():
    body={'request_id':str(uuid.uuid4()),'expected_lab':False,'lab':True,'reason':'declare lab host'}
    lab.LabDesignation.model_validate(body)
    for extra in ({'lab':'true'},{'expected_lab':0},{'tenant_id':str(TENANT)},{'path_b_state':'green'},{'actor_subject':SUBJECT}):
        with pytest.raises(ValidationError):lab.LabDesignation.model_validate(body|extra)


@pytest.mark.asyncio
async def test_current_network_authority_is_nonce_bound_and_rejects_other_targets(monkeypatch):
    import json
    from hypermesh_service import lease_operator_authority as authority
    monkeypatch.setenv('USER_AUTHORITY_URL','https://user.test')
    real_client=httpx.AsyncClient
    mutation={}
    def server(req):
        body=json.loads(req.content)
        assert body['action']=='network.admin' and body['network']=='hyperme.sh'
        assert 'tenant_id' not in body and req.headers['X-Tenant-ID']==str(TENANT)
        return httpx.Response(200,json={**body,'tenant_id':None,'organization_id':None,'subject':SUBJECT,'allowed':True,**mutation})
    monkeypatch.setattr(authority.httpx,'AsyncClient',lambda **kw:real_client(transport=httpx.MockTransport(server)))
    await authority.require_current_network_operator(request(),TENANT,SUBJECT,network='hyperme.sh')
    for invalid in ({'network':'s3r.ch'},{'tenant_id':str(TENANT)},{'subject':str(uuid.uuid4())},
                    {'request_id':str(uuid.uuid4())},{'allowed':False},{'action':'approval.resolve'}):
        mutation=invalid
        with pytest.raises(HTTPException):
            await authority.require_current_network_operator(request(),TENANT,SUBJECT,network='hyperme.sh')


@pytest.mark.parametrize('selling', ['selling', 'paused'])
@pytest.mark.parametrize('state', ['suspended', 'never-run', 'green'])
def test_sustained_bootstrap_designation_does_not_certify_or_change_posture(selling, state):
    host = device()
    host.sell_state = selling
    host.path_b_state = state
    host.certified_environment_hash = None
    health = SimpleNamespace(received_at=datetime.now(UTC), certification_protocols=['sustained-decode-v2'])
    before = deepcopy(vars(host))
    lab.idle_host(host, True, health)
    assert vars(host) == before


@pytest.mark.parametrize('invalid', ['missing', 'stale', 'future', 'legacy', 'intake', 'class', 'inventory'])
def test_sustained_bootstrap_requires_current_accepted_capability(invalid):
    host = device()
    host.path_b_state = 'suspended'
    health = SimpleNamespace(received_at=datetime.now(UTC), certification_protocols=['sustained-decode-v2'])
    if invalid == 'missing': health = None
    if invalid == 'stale': health.received_at -= timedelta(minutes=3)
    if invalid == 'future': health.received_at += timedelta(minutes=1)
    if invalid == 'legacy': health.certification_protocols = []
    if invalid == 'intake': host.path_a = {'intake_result':'rejected'}
    if invalid == 'class': host.class_id = 'unknown'
    if invalid == 'inventory': host.observed_environment_hash = None
    with pytest.raises(HTTPException) as error:
        lab.idle_host(host, True, health)
    assert error.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize('busy_slot', [None, 0, 1, 2, 3])
@pytest.mark.parametrize('automatic', [False, True])
async def test_bootstrap_transaction_keeps_busy_checks_and_only_changes_lab(busy_slot, automatic):
    host = device()
    host.id = uuid.uuid4()
    host.tenant_id = TENANT
    host.lab = False
    host.path_b_state = 'green' if automatic else 'suspended'
    if automatic:
        host.loaded_instance_state = 'green'
        host.loaded_catalog_id = 'preloaded-model'
    host.admin_selling_hold = host.leaser_selling_hold = False
    options = {'required_protocol':'sustained-decode-v2', 'expected_class_id':'nx-volume'} if automatic else {}
    host.sell_state = 'selling'
    before = deepcopy(vars(host))
    health = SimpleNamespace(received_at=datetime.now(UTC), certification_protocols=['sustained-decode-v2'])
    answers = iter([host, None] + ([] if automatic else [health])
                   + [uuid.uuid4() if i == busy_slot else None for i in range(4)])
    class Session:
        def __init__(self): self.added = []
        async def scalar(self, query): return next(answers)
        def add(self, value): self.added.append(value)
        async def flush(self): pass
    session = Session()
    body = lab.LabDesignation(request_id=uuid.uuid4(), expected_lab=False, lab=True, reason='Declare sustained lab')
    if busy_slot is not None:
        with pytest.raises(HTTPException) as error:
            await lab.change(session, TENANT, host.id, body, SUBJECT, **options)
        assert error.value.status_code == 409
        assert vars(host) == before and not session.added
    else:
        result = await lab.change(session, TENANT, host.id, body, SUBJECT, **options)
        assert result['changed'] is True
        assert vars(host) == before | {'lab': True, 'required_certification_protocol':'sustained-decode-v2'}
        assert len(session.added) == 1
        assert session.added[0].actor_subject == SUBJECT


@pytest.mark.asyncio
@pytest.mark.parametrize('blocker', ['admin_selling_hold', 'leaser_selling_hold', 'class', 'failed-load', 'missing-catalog', 'stale-cert'])
async def test_automatic_declaration_rechecks_current_green_host_admission(blocker):
    host = device()
    host.id = uuid.uuid4()
    host.lab = False
    host.admin_selling_hold = host.leaser_selling_hold = False
    if blocker in ('admin_selling_hold', 'leaser_selling_hold'):
        setattr(host, blocker, True)
    if blocker == 'class': host.class_id = 'agx-large'
    if blocker in ('failed-load', 'missing-catalog', 'stale-cert'):
        host.loaded_instance_state = 'failed' if blocker == 'failed-load' else 'green'
        host.loaded_catalog_id = None if blocker == 'missing-catalog' else 'preloaded-model'
    if blocker == 'stale-cert':
        host.certified_environment_hash = None
    answers = iter([host, None, None])
    class Session:
        async def scalar(self, query): return next(answers)
        def add(self, value): raise AssertionError('refusal wrote audit')
    body = lab.LabDesignation(request_id=uuid.uuid4(), expected_lab=False, lab=True, reason='Declared TEST lab')
    before = deepcopy(vars(host))
    with pytest.raises(HTTPException) as error:
        await lab.change(Session(), TENANT, host.id, body, SUBJECT,
            required_protocol='sustained-decode-v2', expected_class_id='nx-volume')
    assert error.value.status_code == 409
    assert vars(host) == before
