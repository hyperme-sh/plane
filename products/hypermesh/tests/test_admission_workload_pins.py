"""Uploaded weights inherit reviewed runtime policy and execute their frozen assignment."""
from copy import deepcopy
import uuid

import pytest
from fastapi import HTTPException
from host_fixture import FYBER_AGX_DEVICE_ID
from hypermesh_service.cert_workload import agent_workload
from hypermesh_service.domain.models import PathBState
from hypermesh_service.lab_queue import queue_lab_soak_for_class
from hypermesh_service.seed import CATALOG_LLAMA_8B,MARKETPLACE_TENANT_ID as TENANT
from hypermesh_service.store import new_seeded_store

IMAGE='example.test/runtime:test'
SOURCE='bartowski/upload@'+'b'*40+'/upload.gguf'
PIN='sha256:'+'c'*64


@pytest.fixture(autouse=True)
def approved_runtime_repository(monkeypatch):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["example.test/runtime"]')


def prepared():
    store=new_seeded_store()
    device=store.devices_for(TENANT)[FYBER_AGX_DEVICE_ID].model_copy(update={
        'lab':True,'enrolled':True,'path_b_state':PathBState.GREEN,})
    store.devices_for(TENANT)[device.id]=device
    core=store.catalog_for(TENANT)[CATALOG_LLAMA_8B].model_copy(update={
        'image_ref':IMAGE,'advertised_context':16384,'runtime':'nvidia'})
    store.catalog_for(TENANT)[core.id]=core
    return store,device,core


def arguments():
    return dict(tenant_id=TENANT,class_id='agx-large',catalog_id='upload-agx-pinned',
        file_hash=PIN,source_ref=SOURCE,size_bytes=123456,admission_id=uuid.uuid4(),runtime='nvidia')


@pytest.mark.asyncio
async def test_assignment_freezes_trusted_image_and_context_with_actual_upload_pins():
    store,device,core=prepared();args=arguments()
    _,soak,pull=await queue_lab_soak_for_class(store,**args)
    stub=store.catalog_for(TENANT)[args['catalog_id']]
    assert stub.image_ref==IMAGE and stub.advertised_context==16384 and stub.onboarding_source_ref==SOURCE
    assert stub.certified is False
    binding=deepcopy(soak.lab_binding)
    assert binding['image_digest']==IMAGE and binding['context_tokens']==16384 and binding['source_ref']==SOURCE
    assert pull.file_hash==PIN and pull.source_ref==SOURCE
    # Neither later class policy nor catalog edits can retarget this assignment.
    store.catalog_for(TENANT)[core.id]=core.model_copy(update={'image_ref':'example.test/runtime:updated','advertised_context':4096})
    store.catalog_for(TENANT)[stub.id]=stub.model_copy(update={'image_ref':None,'onboarding_source_ref':None,'advertised_context':None})
    dispatched=agent_workload(store,device,soak)
    assert dispatched.image_ref==IMAGE and dispatched.certification_context_tokens==16384
    assert dispatched.source_ref==SOURCE and dispatched.file_hash==PIN and dispatched.size_bytes==123456
    assert soak.lab_binding==binding


@pytest.mark.asyncio
@pytest.mark.parametrize('fault',['foreign-image','pinned-image','context','runtime','source','size','hash'])
async def test_incomplete_policy_or_artifact_refuses_before_catalog_job_or_window(fault):
    store,device,core=prepared();args=arguments()
    if fault=='foreign-image':core=core.model_copy(update={'image_ref':'foreign.test/runtime:test'})
    elif fault=='pinned-image':core=core.model_copy(update={'image_ref':'example.test/runtime@sha256:'+'a'*64})
    elif fault=='context':core=core.model_copy(update={'advertised_context':None})
    elif fault=='runtime':core=core.model_copy(update={'runtime':'unknown'})
    elif fault=='source':args['source_ref']='bartowski/upload@main/upload.gguf'
    elif fault=='size':args['size_bytes']=None
    elif fault=='hash':args['file_hash']='unverified'
    store.catalog_for(TENANT)[core.id]=core
    before=set(store.catalog_for(TENANT))
    with pytest.raises(HTTPException) as error:await queue_lab_soak_for_class(store,**args)
    assert error.value.status_code==409
    assert set(store.catalog_for(TENANT))==before
    assert not store.jobs_for(TENANT)
