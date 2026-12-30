"""Versioned measurement and automatic queue unit contracts."""
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service import sustained_certification as s
from hypermesh_service.certification_convergence import current_runtime_result
from hypermesh_service.domain.models import DeviceHealth, JobKind, JobStatus, SellState
from hypermesh_service.interfaces.api import routes
from hypermesh_service.program_client import LocalProgramClient
from hypermesh_service.recertification import certification_current, CERT_MAX_AGE
from hypermesh_service.seed import CATALOG_LLAMA_8B
from test_recertification import fixture, A


class Program(LocalProgramClient):
    def __init__(self):
        super().__init__()
        self.reference = None
        self.publications = []
        self.unavailable = False

    async def envelope_for(self, **kw):
        assert kw['measurement_protocol'] == s.PROTOCOL
        return self.reference

    async def record_envelope(self, **kw):
        self.publications.append(kw)
        if self.unavailable:
            return False
        if self.reference is not None:
            return False
        self.reference = {**kw, 'measurement_verified': True}
        return True


@pytest.fixture
def setup(monkeypatch):
    store, device, now = fixture(SimpleNamespace(state=SimpleNamespace()), CERT_MAX_AGE)
    device = device.model_copy(update={'lab': True, 'certified_environment_hash': None})
    store.devices_for(device.tenant_id)[device.id] = device
    entry = store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B]
    store.catalog_for(device.tenant_id)[entry.id] = entry.model_copy(update={
        'onboarding_source_ref': 'https://models.example.test/model.gguf',
        'size_bytes': 1234, 'file_hash': A,
        'image_ref': SEEDED_LLAMA_RUNTIME,
        'advertised_context': 16384, 'admission_id': None})
    store.device_health_for(device.tenant_id)[device.id] = DeviceHealth(
        device_id=device.id, tenant_id=device.tenant_id, received_at=now,
        certification_protocols=[s.PROTOCOL])
    program = Program()
    monkeypatch.setattr(routes, '_store', lambda _: store)
    monkeypatch.setattr(routes, '_program', lambda _: program)
    monkeypatch.setattr(routes, '_payment', lambda _: None)
    monkeypatch.setattr(routes, '_require_device_auth', AsyncMock(return_value=device))
    return store, device, now, program


def result(device, job, **changes):
    return s.Result(**(dict(device_id=device.id, job_id=job.id, environment_hash=A,
        measurement_protocol=s.PROTOCOL, passed=True, file_hash=A,
        thermal_c=40, measurement=dict(image_ref=job.image_ref,
            decode_tokens=64, decode_elapsed_ms=6400, context_prompt_tokens=16368,
            context_generated_tokens=16, context_elapsed_ms=44000)) | changes))


@pytest.mark.asyncio
async def test_new_protocol_queues_once_and_never_compares_legacy(setup):
    store, device, now, program = setup
    program.envelopes[(device.class_id, CATALOG_LLAMA_8B)] = {'decode_tok_s': 3.12}
    job = await s.renew(store, device, now=now, program=program)
    assert job.kind is JobKind.PATH_B and job.suite_id == s.PROTOCOL
    assert (await s.renew(store, device, now=now, program=program)).id == job.id
    assert job.to_agent_job().measurement_protocol == s.PROTOCOL
    assert job.to_agent_job().report_runtime_identity
    completed = await s.report(object(), result(device, job))
    assert completed['status'] is JobStatus.PASSED
    assert store.catalog_for(device.tenant_id)[job.catalog_id].tokens_per_sec == 10
    assert store.catalog_for(device.tenant_id)[job.catalog_id].certified
    assert program.reference['decode_tok_s'] == 10
    assert program.reference['context'] == 16384
    assert program.envelopes[(device.class_id, CATALOG_LLAMA_8B)]['decode_tok_s'] == 3.12
    current = store.devices_for(device.tenant_id)[device.id]
    assert certification_current(current)
    stamp = current.last_path_b_at
    await s.report(object(), result(device, job))
    assert store.devices_for(device.tenant_id)[device.id].last_path_b_at == stamp
    assert len(program.publications) == 1
    assert "runtime_image_id" not in store.jobs_for(device.tenant_id)[job.id].certification_evidence["result"]
    assert await s.renew(store, current, now=now+timedelta(seconds=1), program=program) is None


@pytest.mark.asyncio
async def test_no_reference_nonlab_busy_or_missing_pins_do_not_queue(setup, monkeypatch):
    store, device, now, program = setup
    assert await s.renew(store, device.model_copy(update={'lab': False}), now=now, program=program) is None
    monkeypatch.setattr(s, 'occupied_for_certification', lambda *a: True)
    assert await s.renew(store, device, now=now, program=program) is None
    monkeypatch.setattr(s, 'occupied_for_certification', lambda *a: False)
    entry = store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B]
    store.catalog_for(device.tenant_id)[entry.id] = entry.model_copy(update={'image_ref': 'runtime:latest'})
    with pytest.raises(HTTPException):
        await s.renew(store, device, now=now, program=program)


@pytest.mark.asyncio
async def test_publication_retry_preserves_original_measurement(setup):
    store, device, now, program = setup
    job = await s.renew(store, device, now=now, program=program)
    body = result(device, job, runtime_image_id="sha256:" + "d" * 64,
                  runtime_manifest_digest="sha256:" + "e" * 64, jetson_l4t_release="R39.2.1")
    program.unavailable = True
    with pytest.raises(HTTPException) as error:
        await s.report(object(), body)
    assert error.value.status_code == 503
    assert not certification_current(store.devices_for(device.tenant_id)[device.id])
    with pytest.raises(HTTPException) as error:
        await s.report(object(), body.model_copy(update={'thermal_c': 42}))
    assert error.value.status_code == 409
    program.unavailable = False
    assert (await s.report(object(), body))['status'] is JobStatus.PASSED
    assert program.publications[0] == program.publications[1]
    stored = store.jobs_for(device.tenant_id)[job.id]
    assert stored.certification_evidence["result"]["runtime_manifest_digest"] == body.runtime_manifest_digest
    runtime = current_runtime_result(device, [stored])
    assert runtime.job_id == job.id and runtime.verdict == "passed"
    assert runtime.runtime_image_id == body.runtime_image_id
    assert runtime.runtime_manifest_digest == body.runtime_manifest_digest
    assert runtime.jetson_l4t_release == "R39.2.1"
    changed = device.model_copy(update={"observed_environment_hash": "sha256:" + "b" * 64})
    assert current_runtime_result(changed, [stored]) is None
    with pytest.raises(HTTPException) as error:
        await s.report(object(), body.model_copy(update={"runtime_image_id": "sha256:" + "f" * 64}))
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_bad_counts_do_not_poison_pending_result(setup):
    store, device, now, program = setup
    job = await s.renew(store, device, now=now, program=program)
    body = result(device, job)
    with pytest.raises(ValidationError):
        result(device, job, runtime_image_id="sha256:invalid")
    bad = body.model_copy(update={'measurement': body.measurement.model_copy(update={'decode_tokens': 65})})
    with pytest.raises(HTTPException):
        await s.report(object(), bad)
    assert store.jobs_for(device.tenant_id)[job.id].certification_evidence is None
    assert (await s.report(object(), body))['status'] is JobStatus.PASSED


@pytest.mark.asyncio
@pytest.mark.parametrize('rate,expected', [(10, JobStatus.PASSED), (6, JobStatus.FAILED)])
async def test_compact_renewal_retains_existing_band(setup, rate, expected):
    store, device, now, program = setup
    pins = s.binding(store, device, CATALOG_LLAMA_8B)
    program.reference = dict(measurement_protocol=s.PROTOCOL, measurement_verified=True,
        fit=True, file_hash=A, runtime=pins['runtime'], context=16384,
        measurement={'image_ref': pins['image_digest']}, decode_tok_s=rate, thermal_c=40)
    job = await s.renew(store, device, now=now, program=program)
    assert job.kind is JobKind.COMPACT_CERT
    assert (await s.report(object(), result(device, job)))['status'] is expected
    assert not program.publications


def test_capability_expires_and_malformed_measurements_reject(setup):
    store, device, now, _ = setup
    assert s.capable(store, device, now)
    assert not s.capable(store, device, now+timedelta(minutes=3))
    for key, value in [('decode_tokens', 3), ('decode_elapsed_ms', 0), ('decode_tokens', True)]:
        with pytest.raises(ValidationError):
            s.Measurement(**(dict(image_ref=SEEDED_LLAMA_RUNTIME,
                decode_tokens=64, decode_elapsed_ms=1000, context_prompt_tokens=16368,
                context_generated_tokens=16, context_elapsed_ms=44000) | {key:value}))


@pytest.mark.asyncio
async def test_http_client_uses_v2_domain_and_never_reads_legacy_reference(monkeypatch):
    import hashlib
    import hmac
    import json
    import httpx
    from hypermesh_service.program_client import HttpProgramClient
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID
    key = 'lab-only-key-'+'k'*40
    seen = []
    def handler(request):
        seen.append(request)
        if request.method == 'GET':
            assert request.url.params['measurement_protocol'] == s.PROTOCOL
            return httpx.Response(200, json=[{'catalog_id': CATALOG_LLAMA_8B, 'measurement_verified': True}])
        assert request.url.path.endswith('/envelopes/initial')
        assert request.headers['If-None-Match'] == '*'
        payload = json.loads(request.content)
        assert payload['protocol_version'] == 2 and payload['measurement_protocol'] == s.PROTOCOL
        assert request.headers['X-Lab-Signature'] == hmac.new(key.encode(), b'aiuditor.lab-envelope.v2\n'+request.content, hashlib.sha256).hexdigest()
        assert payload['envelope']['context'] == 16384
        return httpx.Response(200, json={})
    client = HttpProgramClient('https://aiuditor.invalid', internal_token='token',
        lab_report_key=key, transport=httpx.MockTransport(handler))
    assert await client.envelope_for(tenant_id=MARKETPLACE_TENANT_ID, class_id='agx-large',
        catalog_id=CATALOG_LLAMA_8B, measurement_protocol=s.PROTOCOL) is None
    assert await client.record_envelope(tenant_id=MARKETPLACE_TENANT_ID, class_id='agx-large',
        catalog_id=CATALOG_LLAMA_8B, file_hash=A, runtime='nvidia', context=16384,
        decode_tok_s=10, lab_job_id=uuid.uuid4(), lab_device_id=uuid.uuid4(),
        lab_origin='qualification', measured_at=datetime.now(UTC), binding_sha256='c'*64,
        if_absent=True, measurement_protocol=s.PROTOCOL, measurement={'decode_tokens':64})
    assert len(seen) == 2


@pytest.mark.asyncio
async def test_concurrent_reference_finalizes_outside_band_as_failed(setup):
    store, device, now, program = setup
    job = await s.renew(store, device, now=now, program=program)
    pins = job.lab_binding
    program.reference = dict(measurement_protocol=s.PROTOCOL, measurement_verified=True,
        fit=True, file_hash=A, runtime=pins['runtime'], context=16384,
        measurement={'image_ref':pins['image_digest']}, decode_tok_s=20, thermal_c=40)
    assert (await s.report(object(), result(device, job)))['status'] is JobStatus.FAILED
    assert store.jobs_for(device.tenant_id)[job.id].result_effects_completed_at is not None


@pytest.mark.asyncio
async def test_owner_outage_does_not_fail_heartbeat_or_certify(setup):
    store, device, now, program = setup
    program.envelope_for = AsyncMock(side_effect=RuntimeError('unavailable'))
    await s.automatic_renew(store, device, now=now, program=program)
    assert not certification_current(store.devices_for(device.tenant_id)[device.id])
    assert not [j for j in store.jobs_for(device.tenant_id).values() if j.suite_id == s.PROTOCOL]


@pytest.mark.asyncio
async def test_soak_queue_requires_internal_auth_declared_suite_and_idle_lab(setup):
    from starlette.requests import Request
    store, device, now, program = setup
    def request(token):
        return Request({'type':'http', 'headers':[(b'x-tenant-id',str(device.tenant_id).encode()),
            (b'x-internal-token',token.encode())]})
    body = s.SoakRequest(class_id=device.class_id, catalog_id=CATALOG_LLAMA_8B, measurement_protocol=s.PROTOCOL)
    with pytest.raises(HTTPException) as denied:
        await s.queue_soak(request('wrong'), body)
    assert denied.value.status_code == 401
    auth = request('test-hypermesh-internal-token')
    with pytest.raises(HTTPException) as denied:
        await s.queue_soak(auth, body.model_copy(update={'catalog_id':'arbitrary-model'}))
    assert denied.value.status_code == 409
    answer = await s.queue_soak(auth, body)
    assert answer['measurement_protocol'] == s.PROTOCOL and answer['device_id'] == device.id
    assert (await s.queue_soak(auth, body))['job_id'] == answer['job_id']
    store.devices_for(device.tenant_id)[device.id] = device.model_copy(update={'lab':False})
    with pytest.raises(HTTPException) as denied:
        await s.queue_soak(auth, body)
    assert denied.value.status_code == 409


@pytest.mark.asyncio
async def test_wrong_assignment_or_reference_cannot_certify(setup):
    store, device, now, program = setup
    job = await s.renew(store, device, now=now, program=program)
    body = result(device, job)
    for bad in [body.model_copy(update={'job_id':uuid.uuid4()}),
                body.model_copy(update={'environment_hash':'sha256:'+'f'*64})]:
        with pytest.raises(HTTPException) as denied:
            await s.report(object(), bad)
        assert denied.value.status_code == 409
    program.reference = {'measurement_protocol':'legacy'}
    with pytest.raises(HTTPException):
        await s.reference(program, device, job.lab_binding)
    assert not certification_current(store.devices_for(device.tenant_id)[device.id])


@pytest.mark.asyncio
async def test_failed_probe_finalizes_and_waits_before_retry(setup):
    store, device, now, program = setup
    job = await s.renew(store, device, now=now, program=program)
    failed = result(device, job, passed=False, measurement=None, file_hash=None)
    assert (await s.report(object(), failed))['status'] is JobStatus.FAILED
    current = store.devices_for(device.tenant_id)[device.id]
    assert await s.renew(store, current, now=now+timedelta(seconds=1), program=program) is None
    assert not program.publications


@pytest.mark.asyncio
async def test_sustained_retry_uses_reported_deadline(setup):
    from hypermesh_service.certification_convergence import (
        certification_block_category, certification_progress,
    )

    store, device, now, program = setup
    first = await s.renew(store, device, now=now, program=program)
    jobs = store.jobs_for(device.tenant_id)
    jobs[first.id] = first.model_copy(update={"status": JobStatus.FAILED, "completed_at": now})
    second_at = now + timedelta(minutes=5)
    second = await s.renew(store, device, now=second_at, program=program)
    jobs[second.id] = second.model_copy(update={"status": JobStatus.FAILED, "completed_at": second_at})
    check_at = second_at + timedelta(minutes=5)
    category = certification_block_category(store, device, now=check_at)
    progress = certification_progress(store, device, category, now=check_at)

    assert progress.state == "retry_scheduled"
    assert progress.retry_at == second_at + timedelta(minutes=10)
    assert await s.renew(store, device, now=check_at, program=program) is None
    assert await s.renew(store, device, now=progress.retry_at, program=program) is not None


@pytest.mark.asyncio
async def test_changed_catalog_inputs_retire_old_assignment_and_queue_replacement(setup):
    store, device, now, program = setup
    old = await s.renew(store, device, now=now, program=program)
    entry = store.catalog_for(device.tenant_id)[old.catalog_id]
    store.catalog_for(device.tenant_id)[entry.id] = entry.model_copy(update={
        'onboarding_source_ref':'https://models.example.test/new-source.gguf'})
    new = await s.renew(store, device, now=now+timedelta(seconds=1), program=program)
    assert new.id != old.id and new.source_ref.endswith('/new-source.gguf')
    retired = store.jobs_for(device.tenant_id)[old.id]
    assert retired.status is JobStatus.FAILED and retired.result_effects_completed_at is not None
    with pytest.raises(HTTPException):
        await s.report(object(), result(device, old))
    assert (await s.report(object(), result(device, new)))['status'] is JobStatus.PASSED


@pytest.mark.asyncio
async def test_unaccepted_intake_cannot_queue_or_report_sustained_certification(setup):
    store, device, now, program = setup
    pending = device.model_copy(update={'path_a':device.path_a.model_copy(update={'intake_result':'pending'})})
    assert await s.renew(store, pending, now=now, program=program) is None
    job = await s.renew(store, device, now=now, program=program)
    store.devices_for(device.tenant_id)[device.id] = pending
    with pytest.raises(HTTPException) as denied:
        await s.report(object(), result(device, job))
    assert denied.value.status_code == 403
    assert store.jobs_for(device.tenant_id)[job.id].status is JobStatus.PENDING
    assert not program.publications
    assert not certification_current(store.devices_for(device.tenant_id)[device.id])


@pytest.mark.asyncio
@pytest.mark.parametrize('registered', [False, True])
@pytest.mark.parametrize('intake', ['pending', 'accepted'])
@pytest.mark.parametrize('machine', [False, True])
async def test_sustained_result_machine_auth_uses_fresh_intake(monkeypatch, registered, intake, machine):
    from contextlib import asynccontextmanager
    from starlette.requests import Request
    from hypermesh_service import machine_identity as mi
    tenant, device_id = uuid.uuid4(), uuid.uuid4()
    device = SimpleNamespace(id=device_id, path_a={'intake_result':intake}, path_b_state='green')
    registration = SimpleNamespace(id=uuid.uuid4(), device_id=device_id)
    session = SimpleNamespace(scalar=AsyncMock(side_effect=[registration] if registered else [None,device]))
    @asynccontextmanager
    async def identity_session(tid, *, write):
        assert tid == tenant and not write
        yield session
    monkeypatch.setattr(mi, 'identity_session', identity_session)
    monkeypatch.setattr(mi, 'authenticated_snapshot', AsyncMock(return_value=(device,
        {'path_a_state':intake, 'path_b_state':'green'})))
    monkeypatch.setattr(mi, 'legacy_snapshot', AsyncMock())
    monkeypatch.setattr(mi, 'access_allowed', AsyncMock(return_value=True))
    monkeypatch.setattr(mi, 'configured_authorities', lambda: [])
    token = 'hm_msi_'+str(device_id)+'.unit-only-token' if machine else 'hm_dev_unit-only-token'
    request = Request({'type':'http','method':'POST','scheme':'https',
        'server':('plane.test',443),'path':'/api/v1/hypermesh/agent/certification/sustained-result',
        'query_string':b'', 'state':{},'headers':[(b'x-tenant-id',str(tenant).encode()),
            (b'authorization',('Bearer '+token).encode())]})
    if intake == 'pending':
        with pytest.raises(HTTPException) as denied:
            await mi.runtime_identity(request, token, device_id, allow_recertification=True)
        assert denied.value.status_code == 403
    else:
        assert await mi.runtime_identity(request, token, device_id, allow_recertification=True) == device_id


@pytest.mark.asyncio
async def test_declared_lab_waits_for_sustained_owner_without_legacy_fallback(setup, monkeypatch):
    from hypermesh_service.recertification import renew_if_due
    store, device, now, program = setup
    program.envelope_for = AsyncMock(side_effect=RuntimeError('owner unavailable'))
    await renew_if_due(store, device, now=now, program=program)
    assert not store.jobs_for(device.tenant_id)
    assert device.lab is True
    assert not certification_current(device, now=now)


@pytest.mark.asyncio
@pytest.mark.parametrize('lab_role', [True, False])
async def test_bootstrap_protocol_survives_missing_capability_and_lab_removal(setup, lab_role):
    from hypermesh_service.recertification import renew_if_due
    store, device, now, program = setup
    device = device.model_copy(update={'required_certification_protocol': s.PROTOCOL, 'lab': lab_role})
    store.devices_for(device.tenant_id)[device.id] = device
    store.device_health_for(device.tenant_id)[device.id] = DeviceHealth(
        device_id=device.id, tenant_id=device.tenant_id, received_at=now, certification_protocols=[])
    await renew_if_due(store, device, now=now, program=program)
    assert not store.jobs_for(device.tenant_id)
    assert not certification_current(device, now=now)
    with pytest.raises(HTTPException) as error:
        await routes._apply_agent_job_result(object(), store, device.tenant_id, uuid.uuid4(),
            SimpleNamespace(kind=JobKind.PATH_B, device_id=device.id, suite_id='thin-v1'), SimpleNamespace())
    assert error.value.status_code == 409


@pytest.mark.asyncio
async def test_automatic_producer_uses_required_sustained_protocol(setup):
    from hypermesh_service.host_certification import enqueue_host_cert_job_async, enqueue_host_cert_job

    store, device, now, program = setup
    device = device.model_copy(update={'required_certification_protocol': s.PROTOCOL})
    store.devices_for(device.tenant_id)[device.id] = device
    assert not store.jobs_for(device.tenant_id)
    with pytest.raises(HTTPException):
        enqueue_host_cert_job(store, tenant_id=device.tenant_id, device=device)
    job = await enqueue_host_cert_job_async(store, tenant_id=device.tenant_id, device=device, program=program)
    assert job.suite_id == s.PROTOCOL and job.kind is JobKind.PATH_B


def test_host_certification_schema_preserves_client_fields():
    from hypermesh_service.domain.models import PathBDeviceRuns, PathBRun

    history = PathBDeviceRuns.model_json_schema()
    assert history["title"] == "Host certification history"
    assert history["properties"]["path_b_state"]["title"] == "Host certification status"
    assert history["properties"]["last_path_b_at"]["title"] == "Last Host certification time"
    assert PathBRun.model_json_schema()["title"] == "Host certification run"


@pytest.mark.asyncio
@pytest.mark.parametrize("hardware", ["agx-large", "nx-volume"])
async def test_unmanaged_jetson_with_signature_requires_matching_approval(setup, monkeypatch, hardware):
    from hypermesh_service import certification_shape_registry as registry
    from hypermesh_service.certification_shape import reconcile_shape_intake
    from hypermesh_service.domain.models import HardwareClassId, PathBState
    from hypermesh_service.seed import CATALOG_LLAMA_8B_NX

    monkeypatch.delenv("PLANE_TEST_MANAGED_LABS", raising=False)
    store, device, now, program = setup
    device = device.model_copy(update={
        "class_id": HardwareClassId(hardware), "hardware_shape_signature": A,
        "last_path_b_at": None, "path_b_state": PathBState.UNCERTIFIED,
        "sell_state": SellState.NA,
        "path_a": device.path_a.model_copy(update={"approved_shape_signature": None}),
    })
    catalog = store.catalog_for(device.tenant_id)
    target = CATALOG_LLAMA_8B_NX if hardware == "nx-volume" else CATALOG_LLAMA_8B
    catalog[target] = catalog[CATALOG_LLAMA_8B].model_copy(update={
        "id": target, "class_id": device.class_id, "certified": True,
    })
    devices = store.devices_for(device.tenant_id)
    devices[device.id] = device
    approval = AsyncMock(return_value=True)
    monkeypatch.setattr(registry, "approved", approval)
    assert await s.automatic_renew(store, device, now=now, program=program) is None
    devices[device.id] = reconcile_shape_intake(device, True)
    approval.return_value = False
    assert await s.automatic_renew(store, devices[device.id], now=now, program=program) is None
    approval.return_value = True
    job = await s.automatic_renew(store, devices[device.id], now=now, program=program)
    assert job.kind is JobKind.PATH_B
    assert job.catalog_id == target
    assert job.lab_binding["hardware_shape_signature"] == A
    assert not certification_current(devices[device.id], now=now)
    assert devices[device.id].sell_state is SellState.NA


@pytest.mark.asyncio
async def test_unpaused_matching_shape_can_establish_sustained_reference(setup, monkeypatch):
    from hypermesh_service import certification_shape_registry as registry

    store, device, now, program = setup
    shape = "sha256:" + "a"*64
    owner = device.model_copy(update={
        "lab": False, "sell_state": SellState.SELLING, "hardware_shape_signature": shape,
        "path_a": device.path_a.model_copy(update={"approved_shape_signature": shape}),
    })
    store.devices_for(owner.tenant_id)[owner.id] = owner
    approved = AsyncMock(return_value=True)
    monkeypatch.setattr(registry, "approved", approved)
    job = await s.renew(store, owner, now=now, program=program)
    assert job.kind is JobKind.PATH_B
    assert job.lab_binding["hardware_shape_signature"] == shape
    approved.return_value = False
    with pytest.raises(HTTPException, match="approved hardware shape"):
        await s.report(object(), result(owner, job))
    assert not program.publications
    approved.return_value = True
    assert (await s.report(object(), result(owner, job)))["status"] is JobStatus.PASSED
    assert program.publications[0]["if_absent"] is True
    assert store.devices_for(owner.tenant_id)[owner.id].sell_state == "selling"


def series_measurement(image_ref, durations):
    return {
        "image_ref": image_ref,
        "context_prompt_tokens": 16368, "context_generated_tokens": 16, "context_elapsed_ms": 44000,
        "warmup": {"decode_tokens": 64, "decode_elapsed_ms": 1000},
        "samples": [{"decode_tokens": 64, "decode_elapsed_ms": duration} for duration in durations],
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(("durations", "verdict", "reason"), [
    ((3200, 3200, 3200), JobStatus.PASSED, None),
    ((8000, 8000, 8000), JobStatus.FAILED, "decode_tok_s outside class band"),
    ((3200, 6400, 6400), JobStatus.FAILED, "unstable decode samples"),
])
async def test_series_uses_same_protocol_reference_and_median(setup, monkeypatch, durations, verdict, reason):
    store, device, now, program = setup
    pins = s.binding(store, device, CATALOG_LLAMA_8B, s.SERIES_PROTOCOL)
    reference_measurement = series_measurement(pins["image_digest"], (6400, 6400, 6400))
    reference = dict(measurement_protocol=s.SERIES_PROTOCOL, measurement_verified=True,
        fit=True, file_hash=A, runtime=pins["runtime"], context=16384, revision="b" * 64,
        measurement=reference_measurement, decode_tok_s=10, thermal_c=40,
        measurement_summary=s.SeriesMeasurement.model_validate(reference_measurement).summary())
    monkeypatch.setattr(program, "envelope_for", AsyncMock(return_value=reference))
    job = await s.renew(store, device, now=now, program=program, prefer_series=True)
    assert job.suite_id == s.SERIES_PROTOCOL and job.kind is JobKind.COMPACT_CERT
    assert job.certification_policy == {
        **s.current_series_policy(), "class_reference": s.series_reference_facts(reference),
    }
    # Simulate a policy change after assignment; the original verdict still applies.
    monkeypatch.setattr(s, "current_series_policy", lambda: {
        "revision": "changed", "source": "default", "decode_lower_tolerance": 0.50,
        "max_relative_spread": 1.0, "thermal_slack_c": 0.0,
    })
    measurement = series_measurement(pins["image_digest"], durations)
    body = result(device, job, measurement_protocol=s.SERIES_PROTOCOL, measurement=measurement,
                  runtime_image_id="sha256:" + "d" * 64)
    wrong_environment = body.model_copy(update={"environment_hash": "sha256:" + "e" * 64})
    with pytest.raises(HTTPException) as error:
        await s.report(object(), wrong_environment)
    assert error.value.status_code == 409
    assert store.jobs_for(device.tenant_id)[job.id].certification_evidence is None
    assert (await s.report(object(), body))["status"] is verdict
    stored = store.jobs_for(device.tenant_id)[job.id]
    assert current_runtime_result(device, [stored]).runtime_image_id == body.runtime_image_id
    assert stored.certification_evidence["measurement_summary"] == body.measurement.summary()
    if reason:
        assert reason in stored.dispatch_skip_reason
    assert stored.certification_evidence["class_reference"]["revision"] == reference["revision"]
    if reason == "unstable decode samples":
        current = store.devices_for(device.tenant_id)[device.id]
        assert await s.renew(store, current, now=stored.completed_at, program=program, prefer_series=True) is None


@pytest.mark.asyncio
async def test_series_host_preserves_v2_with_old_reference_owner(setup, monkeypatch):
    store, device, now, program = setup

    async def old_owner(*, measurement_protocol, **_):
        if measurement_protocol == s.SERIES_PROTOCOL:
            raise RuntimeError("unsupported query")
        return None

    monkeypatch.setattr(program, "envelope_for", old_owner)
    assert (await s.renew(store, device, now=now, program=program, prefer_series=True)).suite_id == s.PROTOCOL


@pytest.mark.asyncio
async def test_series_policy_loads_frozen_revision_for_exact_profile(setup, monkeypatch):
    from contextlib import asynccontextmanager
    from hypermesh_service import onboarding_certification

    store, device, _, _ = setup
    pins = s.binding(store, device, CATALOG_LLAMA_8B, s.SERIES_PROTOCOL)
    persisted = {**s.current_series_policy(), "decode_lower_tolerance": 0.12}
    session = AsyncMock()
    session.execute.return_value = SimpleNamespace(scalar_one=lambda: persisted)

    @asynccontextmanager
    async def transaction(tenant):
        assert tenant == device.tenant_id
        yield session

    monkeypatch.setattr(onboarding_certification, "transaction", transaction)
    assert await s.snapshot_series_policy(SimpleNamespace(_persist=object()), device, pins) == persisted
    insert, select = session.execute.await_args_list
    assert "ON CONFLICT" in str(insert.args[0])
    assert "tenant_id = :tenant" in str(select.args[0])
    assert insert.args[1]["key"] == select.args[1]["key"]
    assert insert.args[1]["profile"].encode() == s.canonical(s.series_policy_profile(device, pins))
    assert b"source_ref" not in insert.args[1]["profile"].encode()


@pytest.mark.asyncio
async def test_declared_lab_reference_rechecks_owner_without_shape_approval(setup, monkeypatch):
    from hypermesh_service import managed_lab_fixture as fixture

    store, device, now, program = setup
    owner = device.model_copy(update={
        "hardware_shape_signature": "sha256:" + "a" * 64, "sell_state": SellState.NA,
    })
    monkeypatch.setattr(fixture, "matches", lambda d: d.id == owner.id)
    for change in ({"lab": False}, {"sell_state": SellState.PAUSED}, {"admin_selling_hold": True},
                   {"leaser_selling_hold": True}, {"reboot_required": True}, {"id": uuid.uuid4()}):
        assert not await s.may_establish_reference(owner.model_copy(update=change))
    devices = store.devices_for(owner.tenant_id)
    devices[owner.id] = owner
    job = await s.renew(store, owner, now=now, program=program)
    assert job.kind is JobKind.PATH_B
    devices[owner.id] = owner.model_copy(update={"sell_state": SellState.PAUSED})
    with pytest.raises(HTTPException, match="approved hardware shape"):
        await s.report(object(), result(owner, job))
    assert not program.publications
    devices[owner.id] = owner
    assert (await s.report(object(), result(owner, job)))["status"] is JobStatus.PASSED
    assert program.publications[0]["if_absent"] is True
    assert devices[owner.id].path_a.approved_shape_signature is None
