"""An authenticated intake-approved host can recover only its assigned cert work.

Fresh SQL identity/retirement checks are covered in test_machine_identity_postgres;
these HTTP tests exercise the purpose restriction after that authentication.
"""
from datetime import UTC,datetime,timedelta
import uuid
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

import pytest

from conftest import agent_headers
from host_fixture import FYBER_AGX_DEVICE_ID
from hypermesh_service.domain.models import CertJob,JobKind,JobStatus,PathBState,hash_device_secret
from hypermesh_service.interfaces.api import routes
from hypermesh_service.seed import MARKETPLACE_TENANT_ID,CATALOG_LLAMA_8B
from hypermesh_service.store import new_seeded_store
from hypermesh_service.program_client import LocalProgramClient

ENV='sha256:'+'a'*64


@pytest.fixture
async def recovering(tenant_headers,monkeypatch):
    secret="hm_dev_registered-recertification-test-only"
    store=new_seeded_store()
    device=store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    device=device.model_copy(update={'enrolled':True,'lab':False,'device_secret_hash':hash_device_secret(secret),'path_b_state':PathBState.SUSPENDED,'observed_environment_hash':ENV,'certified_environment_hash':None})
    store.devices_for(device.tenant_id)[device.id]=device
    original=routes._require_device_auth
    async def authenticated(request,store,claimed_device_id,**kwargs):
        found=await original(request,store,claimed_device_id,**kwargs)
        if kwargs.get('allow_recertification'):
            request.state.recertification_only=True
        return found
    monkeypatch.setattr(routes,'_require_device_auth',authenticated)
    from hypermesh_service.private_models import renter
    @asynccontextmanager
    async def slot(device):
        yield
    monkeypatch.setattr(renter,'model_poll_slot',slot)
    app=FastAPI()
    app.state.hm_store=store
    app.state.program_client=LocalProgramClient()
    app.include_router(routes.router,prefix='/api/v1')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        yield store,device,agent_headers(tenant_headers,secret),client


def assigned(store,device,*,kind=JobKind.COMPACT_CERT,**changes):
    values=dict(id=uuid.uuid4(),tenant_id=device.tenant_id,device_id=device.id,
                kind=kind,status=JobStatus.PENDING,environment_hash=ENV,
                catalog_id=CATALOG_LLAMA_8B,suite_id='pack-v1',created_at=datetime.now(UTC))
    values.update(changes)
    job=CertJob(**values)
    store.jobs_for(device.tenant_id)[job.id]=job
    return job


@pytest.mark.parametrize('kind',[JobKind.PATH_B,JobKind.COMPACT_CERT])
async def test_only_current_assigned_cert_dispatches_ahead_of_customer_work(recovering,kind):
    store,device,headers,http_client=recovering
    ordinary=assigned(store,device,kind=JobKind.LEASE_START,created_at=datetime.now(UTC)-timedelta(minutes=1))
    expected=assigned(store,device,kind=kind)
    response=await http_client.get('/api/v1/hypermesh/agent/jobs',params={'device_id':str(device.id)},headers=headers)
    assert response.status_code==200,response.text
    assert response.json()['job_id']==str(expected.id)
    assert store.jobs_for(device.tenant_id)[ordinary.id].status is JobStatus.PENDING
    assert store.devices_for(device.tenant_id)[device.id].path_b_state is PathBState.SUSPENDED


@pytest.mark.parametrize('change',[{'kind':JobKind.LEASE_START},{'kind':JobKind.LAB_PULL},
    {'device_id':uuid.UUID('11111111-1111-1111-1111-111111111111')},
    {'tenant_id':uuid.UUID('22222222-2222-2222-2222-222222222222')},
    {'environment_hash':'sha256:'+'b'*64},{'environment_hash':None},{'status':JobStatus.FAILED}])
async def test_no_ordinary_foreign_stale_or_unassigned_work(recovering,change):
    store,device,headers,http_client=recovering
    assigned(store,device,**change)
    response=await http_client.get('/api/v1/hypermesh/agent/jobs',params={'device_id':str(device.id)},headers=headers)
    assert response.status_code == 204, response.text
    assert response.content == b""


def sample(store,device,job):
    entry=store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B]
    return {'device_id':str(device.id),'catalog_id':CATALOG_LLAMA_8B,'runtime':'nvidia',
            'certification_job_id':str(job.id),'environment_hash':ENV,
            'image_hash':entry.file_hash,'image_ref':entry.image_ref,'prompt_pack':'pack-v1',
            'sample_ms':1000,'decode_tok_s':10,'sustained':True,'thermal_c':40}


async def test_pending_compact_scorecard_is_allowed_without_greening_host(recovering):
    store,device,headers,http_client=recovering
    job=assigned(store,device)
    response=await http_client.post('/api/v1/hypermesh/agent/scorecard',headers=headers,json=sample(store,device,job))
    assert response.status_code==200,response.text
    assert response.json()['certification_job_id']==str(job.id)
    assert store.devices_for(device.tenant_id)[device.id].path_b_state is PathBState.SUSPENDED


@pytest.mark.parametrize('change',[{'kind':JobKind.LEASE_START},
    {'device_id':uuid.UUID('11111111-1111-1111-1111-111111111111')},
    {'tenant_id':uuid.UUID('22222222-2222-2222-2222-222222222222')},
    {'environment_hash':'sha256:'+'b'*64},{'environment_hash':None}])
async def test_scorecard_requires_own_current_certification_assignment(recovering,change):
    store,device,headers,http_client=recovering
    job=assigned(store,device,**change)
    response=await http_client.post('/api/v1/hypermesh/agent/scorecard',headers=headers,json=sample(store,device,job))
    assert response.status_code==403,response.text
    assert not store.scorecards_for(device.tenant_id)


async def test_recovery_does_not_preempt_a_live_lease(recovering):
    from test_lease_heartbeat_loss_postgres import _lease
    from hypermesh_service.domain.models import LeaseStatus
    store,device,headers,http_client=recovering
    lease=_lease(device.tenant_id,LeaseStatus.ACTIVE).model_copy(update={'device_id':device.id})
    store.leases_for(device.tenant_id)[lease.id]=lease
    job=assigned(store,device)
    response=await http_client.get('/api/v1/hypermesh/agent/jobs',params={'device_id':str(device.id)},headers=headers)
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert store.jobs_for(device.tenant_id)[job.id].status is JobStatus.PENDING
    assert store.leases_for(device.tenant_id)[lease.id].status is LeaseStatus.ACTIVE


async def test_recovery_preserves_a_pending_model_pull_disk_hold(recovering,monkeypatch):
    from hypermesh_service import lab_pull_disk
    store,device,headers,http_client=recovering
    assigned(store,device,kind=JobKind.LAB_PULL)
    job=assigned(store,device)
    monkeypatch.setattr(lab_pull_disk,'reported_disk_space',lambda *_:(0,0))
    monkeypatch.setattr(lab_pull_disk,'_emit_hold',lambda *_:None)
    response=await http_client.get('/api/v1/hypermesh/agent/jobs',params={'device_id':str(device.id)},headers=headers)
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert 'waiting on lab_pull' in store.jobs_for(device.tenant_id)[job.id].dispatch_skip_reason


async def test_recovery_refuses_an_unbound_scorecard(recovering):
    store,device,headers,http_client=recovering
    job=assigned(store,device)
    body=sample(store,device,job)
    body['certification_job_id']=None
    response=await http_client.post('/api/v1/hypermesh/agent/scorecard',headers=headers,json=body)
    assert response.status_code==403
    assert not store.scorecards_for(device.tenant_id)


@pytest.mark.parametrize('kind', [JobKind.PATH_B, JobKind.COMPACT_CERT])
async def test_recovery_samples_cannot_publish_catalog_throughput(recovering, kind):
    from hypermesh_service.scorecard import refresh_catalog_tokens
    store, device, headers, http_client = recovering
    entry = store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B]
    store.catalog_for(device.tenant_id)[entry.id] = entry.model_copy(update={'tokens_per_sec': 12.5})
    job = assigned(store, device, kind=kind)
    body = sample(store, device, job)
    body['decode_tok_s'] = 999999
    response = await http_client.post('/api/v1/hypermesh/agent/scorecard', headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()['decode_tok_s'] == 999999  # Retained for certification only.
    assert store.catalog_for(device.tenant_id)[entry.id].tokens_per_sec == 12.5
    # A later recomputation must not promote the staged measurement either.
    store.jobs_for(device.tenant_id)[job.id] = job.model_copy(update={'status': JobStatus.FAILED})
    refresh_catalog_tokens(store, device.tenant_id, entry.id, incoming_qualifies=True)
    assert store.catalog_for(device.tenant_id)[entry.id].tokens_per_sec == 12.5


@pytest.mark.parametrize('verdict',[JobStatus.PENDING,JobStatus.FAILED])
async def test_recovery_samples_cannot_reprice_catalog_before_pass(recovering,verdict):
    from hypermesh_service.scorecard import latest_catalog_rate,refresh_catalog_tokens
    from hypermesh_service.persist import MemoryPersistSession
    from hypermesh_service.store import HypermeshStore
    store,device,headers,http_client=recovering
    job=assigned(store,device)
    original=store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B].tokens_per_sec
    body=sample(store,device,job)
    body['decode_tok_s']=999999
    response=await http_client.post('/api/v1/hypermesh/agent/scorecard',headers=headers,json=body)
    assert response.status_code==200,response.text
    assert store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B].tokens_per_sec==original
    store.jobs_for(device.tenant_id)[job.id]=job.model_copy(update={'status':verdict})
    recovered=HypermeshStore(MemoryPersistSession(store._persist.snapshot()))
    assert latest_catalog_rate(recovered,device.tenant_id,CATALOG_LLAMA_8B)!=999999
    # A later ordinary refresh must not pick up the staged recovery sample.
    refresh_catalog_tokens(recovered,device.tenant_id,CATALOG_LLAMA_8B,incoming_qualifies=True)
    assert recovered.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B].tokens_per_sec!=999999


async def test_empty_recovery_poll_is_idle_without_changing_qualification(recovering):
    store, device, headers, client = recovering
    response = await client.get(
        "/api/v1/hypermesh/agent/jobs", params={"device_id": str(device.id)}, headers=headers
    )
    assert response.status_code == 204, response.text
    assert response.content == b""
    assert store.devices_for(device.tenant_id)[device.id].path_b_state is PathBState.SUSPENDED


@pytest.mark.parametrize("tier,outcomes,status_code,phase", [
    ("test", ["connect", "connect", 200], 204, "reconnected"),
    ("test", ["connect"] * 4, 503, "exhausted"),
    ("test", ["read"], 503, "unavailable auth"),
    ("test", [403], 403, None),
    ("test", [503], 503, "unavailable auth"),
    ("prod", ["connect"], 503, None),
])
async def test_poll_local_auth_reconnect(recovering, monkeypatch, caplog, tier, outcomes, status_code, phase):
    from unittest.mock import AsyncMock
    from hypermesh_service import machine_identity as mi

    _, device, headers, client = recovering
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
    monkeypatch.delenv("AIUDITOR_IDENTITY_AUTHORITIES", raising=False)
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "http://aiuditor:8000")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", "fixture-only")
    monkeypatch.setattr(mi.asyncio, "sleep", AsyncMock())
    calls = []

    async def post(self, url, **kwargs):
        result = outcomes[len(calls)]
        calls.append(url)
        if result == "connect":
            raise httpx.ConnectError("private")
        if result == "read":
            raise httpx.ReadError("private")
        return httpx.Response(result, json={"active": True}, request=httpx.Request("POST", url))

    async def authenticate(*args, **kwargs):
        await mi.authority(device.tenant_id, "introspect", {})
        return device

    select = AsyncMock(return_value=routes.Response(status_code=204))
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    monkeypatch.setattr(routes, "_require_device_auth", authenticate)
    monkeypatch.setattr(routes, "_agent_pull_selected", select)
    reply = await client.get("/api/v1/hypermesh/agent/jobs", params={"device_id": str(device.id)}, headers=headers)
    assert reply.status_code == status_code
    assert len(calls) == len(outcomes)
    assert select.await_count == int(status_code == 204)
    assert not mi.poll_auth.get()
    if phase:
        assert phase in caplog.text
    else:
        assert "TEST job poll" not in caplog.text
    assert "fixture-only" not in caplog.text and "private" not in caplog.text
