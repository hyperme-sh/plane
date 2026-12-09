"""Only persisted assigned lab results may reach the dedicated signer."""
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from host_fixture import FYBER_AGX_DEVICE_ID
from hypermesh_service.domain.models import CertJob, JobKind, JobStatus, PathBState, ScorecardRecord
from hypermesh_service.lab_reports import binding_for_job, canonical, PURPOSE
from hypermesh_service.program_client import HttpProgramClient, LocalProgramClient
from hypermesh_service.scorecard import maybe_record_lab_envelope
from hypermesh_service.seed import CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store

@pytest.fixture
def measured():
    store = new_seeded_store()
    tid = MARKETPLACE_TENANT_ID
    now = datetime.now(UTC) - timedelta(seconds=2)
    env = 'sha256:' + 'e'*64
    device = store.devices_for(tid)[FYBER_AGX_DEVICE_ID].model_copy(update={
        'enrolled': True, 'observed_environment_hash': env, 'certified_environment_hash': env,
        'path_b_state': PathBState.GREEN, 'last_path_b_at': now})
    store.devices_for(tid)[device.id] = device
    entry = store.catalog_for(tid)[CATALOG_LLAMA_8B]
    job = CertJob(id=uuid.uuid4(), tenant_id=tid, device_id=device.id, kind=JobKind.PATH_B,
        status=JobStatus.PASSED, catalog_id=entry.id, environment_hash=env,
        created_at=now-timedelta(minutes=1), completed_at=now,
        lab_binding=binding_for_job(tid, device, entry))
    store.jobs_for(tid)[job.id] = job
    row = ScorecardRecord(id=uuid.uuid4(), tenant_id=tid, device_id=device.id,
        catalog_id=entry.id, class_id=device.class_id, serial=device.serial,
        image_hash=entry.file_hash, runtime=entry.runtime, prompt_pack='pack-v1',
        image_ref=entry.image_ref, sample_ms=1000, decode_tok_s=10,
        sustained=True, thermal_c=50, environment_hash=env,
        certification_job_id=job.id, recorded_at=now)
    return store, tid, device, job, row

async def test_assigned_measured_result_signs_exact_frozen_binding(measured):
    store, tid, device, job, row = measured
    key = 'test-lab-authority-' + 'x'*40
    posted = []
    def handler(request):
        if request.method == 'GET':
            return httpx.Response(200, json=[])
        assert 'X-Internal-Token' not in request.headers
        assert request.headers['X-Lab-Signature'] == hmac.new(key.encode(), PURPOSE+request.content, hashlib.sha256).hexdigest()
        posted.append(json.loads(request.content))
        return httpx.Response(201, json={})
    client = HttpProgramClient('http://aiuditor.test', internal_token='read-only',
        lab_report_key=key, transport=httpx.MockTransport(handler))
    assert await maybe_record_lab_envelope(store, tid, device, row, program=client)
    assert len(posted) == 1
    report = posted[0]
    assert report['job_id'] == str(job.id)
    assert report['device_id'] == str(device.id)
    assert report['tenant_id'] == str(tid)
    assert report['binding_sha256'] == hashlib.sha256(canonical(job.lab_binding)).hexdigest()
    assert report['envelope']['file_hash'] == row.image_hash
    assert report['envelope']['context'] is None

@pytest.mark.parametrize('fault', ['unassigned','wrong-device','wrong-tenant','wrong-artifact',
    'stale-environment','catalog-drift','not-completed','compact','no-binding','unsustained'])
async def test_invalid_source_cannot_reach_signer(measured, fault):
    store, tid, device, job, row = measured
    if fault == 'unassigned': row.certification_job_id = uuid.uuid4()
    elif fault == 'wrong-device': row.device_id = uuid.uuid4()
    elif fault == 'wrong-tenant': row.tenant_id = uuid.uuid4()
    elif fault == 'wrong-artifact': row.image_hash = 'sha256:'+'a'*64
    elif fault == 'stale-environment': row.environment_hash = 'sha256:'+'a'*64
    elif fault == 'catalog-drift': store.catalog_for(tid)[row.catalog_id].file_hash = 'sha256:'+'a'*64
    elif fault == 'not-completed': job.status = JobStatus.PENDING
    elif fault == 'compact': job.kind = JobKind.COMPACT_CERT
    elif fault == 'no-binding': job.lab_binding = None
    elif fault == 'unsustained': row.sustained = False
    client = LocalProgramClient()
    assert not await maybe_record_lab_envelope(store, tid, device, row, program=client)
    assert client.envelope_calls == []

async def test_path_b_does_not_replace_context_qualified_baseline(measured):
    store, tid, device, job, row = measured
    requests = []
    def handler(request):
        requests.append(request.method)
        return httpx.Response(200, json=[{'catalog_id': row.catalog_id,
            'context':4096, 'revision':'a'*64}])
    client = HttpProgramClient('http://aiuditor.test', internal_token='read-only',
        lab_report_key='test-lab-authority-'+'x'*40, transport=httpx.MockTransport(handler))
    assert not await maybe_record_lab_envelope(store, tid, device, row, program=client)
    assert requests == ['GET']


def test_dispatch_uses_one_frozen_assignment_after_catalog_edit(measured):
    from hypermesh_service.cert_workload import agent_workload
    store, tid, device, job, row = measured
    before = agent_workload(store, device, job)
    entry = store.catalog_for(tid)[row.catalog_id]
    store.catalog_for(tid)[row.catalog_id] = entry.model_copy(update={
        'file_hash':'sha256:'+'f'*64, 'size_bytes':123, 'runtime':'different-runtime',
        'image_ref':'registry.test/different:test',
        'source_repo':'different/model', 'source_commit':'f'*40, 'source_path':'different.gguf'})
    after = agent_workload(store, device, job)
    assert after == before
    assert after.file_hash == job.lab_binding['file_hash']
    assert after.size_bytes == job.lab_binding['size_bytes']
    assert after.source_ref == job.lab_binding['source_ref']


def test_accepted_lab_sample_can_update_catalog_throughput(measured):
    from hypermesh_service.scorecard import refresh_catalog_tokens
    store, tid, device, job, row = measured
    store.scorecards_for(tid)[row.id] = row
    refresh_catalog_tokens(store, tid, row.catalog_id, incoming_qualifies=True)
    assert store.catalog_for(tid)[row.catalog_id].tokens_per_sec == row.decode_tok_s
