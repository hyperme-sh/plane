from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Path B admission soaks hop sandbox reports when catalog has admission_id."""


import uuid

import pytest

from hypermesh_service.domain.models import PathBState
from hypermesh_service.lab_queue import queue_lab_soak_for_class as queue_soak
from hypermesh_service.leases import apply_job_result
from hypermesh_service.program_client import LocalProgramClient
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store


@pytest.fixture(autouse=True)
def approved_runtime_repository(monkeypatch):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["example.test/runtime"]')


async def queued_test_soak(*args,**kwargs):
    if kwargs.get('admission_id') is not None:
        kwargs.setdefault('source_ref','bartowski/upload@'+'a'*40+'/upload.gguf')
        kwargs.setdefault('size_bytes',100)
    return await queue_soak(*args,**kwargs)


def _ready_lab(store):
    from hypermesh_service.core_suite import resolve_core_suite
    core_id=resolve_core_suite('agx-large')[1]
    core=store.catalog_for(MARKETPLACE_TENANT_ID)[core_id]
    store.catalog_for(MARKETPLACE_TENANT_ID)[core_id]=core.model_copy(update={
        'image_ref':'example.test/runtime:test','runtime':'nvidia','advertised_context':16384})
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID] = device.model_copy(
        update={
            "enrolled": True,
            "path_b_state": PathBState.GREEN,
            }
    )


@pytest.mark.asyncio
async def test_path_b_with_admission_id_hops_sandbox_report():
    store = new_seeded_store()
    _ready_lab(store)
    admission_id = uuid.uuid4()
    program = LocalProgramClient()
    _, soak, _ = await queued_test_soak(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="upload-soak-test",
        file_hash="sha256:" + ("ab" * 32),
        admission_id=admission_id,
    )
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[soak.catalog_id].admission_id == admission_id

    await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        soak,
        passed=True,
        image_hash="sha256:" + ("ab" * 32),
        egress_ok=True,
        egress_reason="overlay_publish_only",
        program=program,
    )
    assert len(program.sandbox_calls) == 1
    call = program.sandbox_calls[0]
    assert call["admission_id"] == admission_id
    assert call["soak_passed"] is True
    assert call["egress_ok"] is True
    assert call["egress_reason"] == "overlay_publish_only"


@pytest.mark.asyncio
async def test_path_b_without_admission_id_skips_sandbox_hop():
    store = new_seeded_store()
    _ready_lab(store)
    program = LocalProgramClient()
    _, soak, _ = await queued_test_soak(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="crawl-soak-test",
        file_hash="sha256:" + ("11" * 32),
    )
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[soak.catalog_id].admission_id is None

    await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        soak,
        passed=True,
        image_hash="sha256:" + ("22" * 32),
        egress_ok=True,
        egress_reason="overlay_publish_only",
        program=program,
    )
    assert program.sandbox_calls == []


@pytest.mark.asyncio
async def test_path_b_admission_omitted_egress_still_hops_fail_closed_fields():
    store = new_seeded_store()
    _ready_lab(store)
    admission_id = uuid.uuid4()
    program = LocalProgramClient()
    _, soak, _ = await queued_test_soak(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="upload-egress-missing",
        file_hash="sha256:" + ("33" * 32),
        admission_id=admission_id,
    )
    await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        soak,
        passed=False,
        image_hash=None,
        egress_ok=None,
        egress_reason=None,
        program=program,
    )
    assert len(program.sandbox_calls) == 1
    assert program.sandbox_calls[0]["soak_passed"] is False
    assert program.sandbox_calls[0]["egress_ok"] is None


@pytest.mark.asyncio
async def test_report_uses_frozen_assignment_and_retries_durable_observation():
    from fastapi import HTTPException
    from hypermesh_service.domain.models import JobStatus
    from hypermesh_service.lab_reports import admission_assignment
    from hypermesh_service.persist import dump_for_persist, _job_from_row
    store = new_seeded_store(); _ready_lab(store)
    admission_id = uuid.uuid4()
    _, job, _ = await queued_test_soak(store,tenant_id=MARKETPLACE_TENANT_ID,
        class_id='agx-large',catalog_id='retry-admission',file_hash='sha256:'+'ab'*32,
        admission_id=admission_id)
    assignment=admission_assignment(job)
    entry=store.catalog_for(MARKETPLACE_TENANT_ID)[job.catalog_id]
    store.catalog_for(MARKETPLACE_TENANT_ID)[job.catalog_id]=entry.model_copy(update={'admission_id':uuid.uuid4()})
    class Unavailable(LocalProgramClient):
        async def record_admission_sandbox(self,**kwargs):
            return False
    with pytest.raises(HTTPException) as error:
        await apply_job_result(store,MARKETPLACE_TENANT_ID,job,passed=True,
            image_hash=job.file_hash,egress_ok=True,egress_reason='overlay_publish_only',program=Unavailable())
    assert error.value.status_code==503
    saved=store.jobs_for(MARKETPLACE_TENANT_ID)[job.id]
    assert saved.status is JobStatus.PASSED and saved.result_effects_completed_at is None
    restarted=_job_from_row(dump_for_persist(saved))
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id]=restarted
    program=LocalProgramClient()
    await apply_job_result(store,MARKETPLACE_TENANT_ID,restarted,passed=False,
        image_hash=None,egress_ok=False,egress_reason='forged_retry',program=program)
    call=program.sandbox_calls[0]
    assert call['admission_id']==admission_id
    assert call['assignment']==assignment
    assert call['measured_at']==saved.completed_at.isoformat()
    assert call['soak_passed'] is True and call['egress_ok'] is True
    assert call['egress_reason']=='overlay_publish_only'


@pytest.mark.asyncio
async def test_another_admission_cannot_reuse_pending_run():
    from fastapi import HTTPException
    store=new_seeded_store();_ready_lab(store)
    kwargs=dict(store=store,tenant_id=MARKETPLACE_TENANT_ID,class_id='agx-large',
        catalog_id='pending-upload',file_hash='sha256:'+'ab'*32)
    await queued_test_soak(**kwargs,admission_id=uuid.uuid4())
    with pytest.raises(HTTPException) as error:
        await queued_test_soak(**kwargs,admission_id=uuid.uuid4())
    assert error.value.status_code==409


@pytest.mark.asyncio
async def test_wrong_artifact_cannot_produce_signed_pass():
    store=new_seeded_store();_ready_lab(store)
    _,job,_=await queued_test_soak(store,tenant_id=MARKETPLACE_TENANT_ID,
        class_id='agx-large',catalog_id='wrong-upload',file_hash='sha256:'+'ab'*32,
        admission_id=uuid.uuid4())
    program=LocalProgramClient()
    await apply_job_result(store,MARKETPLACE_TENANT_ID,job,passed=True,
        image_hash='sha256:'+'cd'*32,egress_ok=True,program=program)
    assert program.sandbox_calls[0]['soak_passed'] is False


@pytest.mark.asyncio
async def test_http_producer_signs_only_dedicated_contract():
    import hashlib,hmac,json
    import httpx
    from hypermesh_service.program_client import HttpProgramClient
    from hypermesh_service.lab_reports import admission_assignment
    store=new_seeded_store();_ready_lab(store)
    _,job,_=await queued_test_soak(store,tenant_id=MARKETPLACE_TENANT_ID,
        class_id='agx-large',catalog_id='signed-upload',file_hash='sha256:'+'ab'*32,
        admission_id=uuid.uuid4())
    requests=[]
    def receive(request):
        requests.append(request)
        return httpx.Response(200,json={})
    key='sandbox-report-key-'+'x'*40
    client=HttpProgramClient(base_url='https://program.test',internal_token='generic',
        lab_report_key=key,transport=httpx.MockTransport(receive))
    assignment=admission_assignment(job)
    assert await client.record_admission_sandbox(tenant_id=job.tenant_id,
        admission_id=uuid.UUID(assignment['admission_id']),assignment=assignment,
        measured_at=job.created_at.isoformat(),soak_passed=True,egress_ok=True)
    request=requests[0]
    assert 'X-Internal-Token' not in request.headers
    assert request.headers['X-Lab-Signature']==hmac.new(key.encode(),
        b'aiuditor.admission-sandbox.v1\n'+request.content,hashlib.sha256).hexdigest()
    assert json.loads(request.content)['job_id']==str(job.id)
    client._lab_report_key='generic'
    assert not await client.record_admission_sandbox(tenant_id=job.tenant_id,
        admission_id=uuid.UUID(assignment['admission_id']),assignment=assignment,
        measured_at=job.created_at.isoformat(),soak_passed=True)
    assert len(requests)==1


@pytest.mark.asyncio
async def test_quarantine_scorecard_cannot_certify_before_named_allow():
    from types import SimpleNamespace
    from hypermesh_service.scorecard import _tag_catalog
    from hypermesh_service.catalog_promote import promote_upload_catalog
    from hypermesh_service.domain.models import CatalogPromote
    store=new_seeded_store();_ready_lab(store)
    admission_id=uuid.uuid4()
    _,job,_=await queued_test_soak(store,tenant_id=MARKETPLACE_TENANT_ID,
        class_id='agx-large',catalog_id='pending-certification',file_hash='sha256:'+'ab'*32,
        admission_id=admission_id)
    sample=SimpleNamespace(catalog_id=job.catalog_id,class_id='agx-large',
        sustained=True,
        image_ref='example.test/runtime:test',decode_tok_s=10,runtime='nvidia')
    _tag_catalog(store,MARKETPLACE_TENANT_ID,sample)
    assert not store.catalog_for(MARKETPLACE_TENANT_ID)[job.catalog_id].certified
    promote_upload_catalog(store,MARKETPLACE_TENANT_ID,CatalogPromote(
        catalog_id=job.catalog_id,class_id='agx-large',artifact_name='upload',
        file_hash=job.file_hash,admission_id=admission_id))
    assert not store.catalog_for(MARKETPLACE_TENANT_ID)[job.catalog_id].certified
    from hypermesh_service.lab_reports import binding_for_job
    promoted=store.catalog_for(MARKETPLACE_TENANT_ID)[job.catalog_id]
    device=store.devices_for(MARKETPLACE_TENANT_ID)[job.device_id]
    assert 'admission_id' not in binding_for_job(MARKETPLACE_TENANT_ID,device,promoted)
    # The original quarantine job retains its assignment independently.
    assert job.lab_binding['admission_id']==str(admission_id)
    _tag_catalog(store,MARKETPLACE_TENANT_ID,sample)
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[job.catalog_id].certified


def test_ordinary_catalog_refresh_cannot_erase_upload_provenance():
    from fastapi import HTTPException
    from hypermesh_service.lab_queue import ensure_catalog_stub
    store=new_seeded_store()
    admission_id=uuid.uuid4()
    kwargs=dict(store=store,tenant_id=MARKETPLACE_TENANT_ID,catalog_id='provenance',
        class_id='agx-large',artifact_name='upload',file_hash='sha256:'+'ab'*32)
    original=ensure_catalog_stub(**kwargs,admission_id=admission_id)
    refreshed=ensure_catalog_stub(**kwargs)
    assert refreshed.admission_id==original.admission_id==admission_id
    assert not refreshed.certified
    with pytest.raises(HTTPException) as error:
        ensure_catalog_stub(**kwargs,admission_id=uuid.uuid4())
    assert error.value.status_code==409
    assert store.catalog_for(MARKETPLACE_TENANT_ID)['provenance']==refreshed


@pytest.mark.asyncio
async def test_unbound_quarantine_result_is_refused_then_explicitly_requeued():
    from fastapi import HTTPException
    from hypermesh_service.lab_reports import admission_assignment
    store=new_seeded_store();_ready_lab(store)
    admission_id=uuid.uuid4()
    kwargs=dict(store=store,tenant_id=MARKETPLACE_TENANT_ID,class_id='agx-large',
        catalog_id='unbound-quarantine',file_hash='sha256:'+'ab'*32,admission_id=admission_id)
    _,job,pull=await queued_test_soak(**kwargs)
    unbound=job.model_copy(update={'lab_binding':{k:v for k,v in job.lab_binding.items() if k!='admission_id'}})
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id]=unbound
    program=LocalProgramClient()
    before=store.devices_for(MARKETPLACE_TENANT_ID)[job.device_id]
    with pytest.raises(HTTPException) as error:
        await apply_job_result(store,MARKETPLACE_TENANT_ID,unbound,passed=True,
            image_hash=job.file_hash,egress_ok=True,program=program)
    assert error.value.status_code==409
    assert store.devices_for(MARKETPLACE_TENANT_ID)[job.device_id]==before
    assert store.jobs_for(MARKETPLACE_TENANT_ID)[job.id].result_effects_completed_at is None
    assert not program.sandbox_calls
    _,fresh,_=await queued_test_soak(**kwargs)
    assert fresh.id!=job.id and admission_assignment(fresh)['admission_id']==str(admission_id)
    assert store.jobs_for(MARKETPLACE_TENANT_ID)[job.id].status.value=='failed'
    assert store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].status.value=='failed'
    # A late old-device result cannot certify or replace the fresh assignment.
    await apply_job_result(store,MARKETPLACE_TENANT_ID,unbound,passed=True,
        image_hash=job.file_hash,egress_ok=True,program=program)
    assert not program.sandbox_calls
