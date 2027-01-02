"""Native certificates use their own measurement protocol and remain paused."""
import copy
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from hypermesh_service import native_certification as native
from hypermesh_service import onboarding_certification as cert
from test_onboarding_certification import state  # noqa: F401


@pytest.fixture
async def native_client(state, monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    state.device.serial = "test-mac-serial"
    state.device.class_id = native.CLASS
    state.device.environment_changed_at = None
    state.device.observed_environment_hash = None
    state.device.certified_environment_hash = None
    state.entry.class_id, state.entry.runtime = native.CLASS, native.PROTOCOL
    state.records = []
    state.reference_runtime = native.PROTOCOL
    state.other_pending = False
    monkeypatch.setenv('HYPERMESH_NATIVE_METAL_POLICY', '{"runtime_sha256":"'+'b'*64+'","collector_commit":"'+'d'*40+'"}')
    class Session:
        async def __aenter__(self):return self
        async def __aexit__(self,*args):pass
        async def scalar(self,stmt):
            entity=stmt.column_descriptions[0]['entity'];params=stmt.compile().params
            if entity is cert.HypermeshCatalogEntry:return state.entry
            if entity is cert.HypermeshDevice:return state.device
            from hypermesh_service.models import HypermeshHardwareClass
            if entity is HypermeshHardwareClass:return uuid.uuid4()
            if entity is cert.HypermeshOnboardingRun:
                if 'planned' in params.values():return SimpleNamespace(manifest={'purpose':'lab-qualification-v1'}) if state.other_pending else next((r for r in state.runs.values() if r.state=='planned'),None)
                if "passed" in params.values() and native.VULKAN_PROTOCOL in params.values():
                    return next((r for r in state.runs.values()
                                 if r.state == "passed" and r.approved_at is None
                                 and r.manifest["purpose"] == native.QUALIFICATION), None)
                if 'failed' in params.values():return next((r for r in state.runs.values() if r.state=='failed' and r.completed_at==state.device.last_path_b_at),None)
                return next((r for k,r in state.runs.items() if k in params.values()), None)
            if entity is native.HypermeshScorecard:return next((r for r in state.records if isinstance(r, entity)),None)
            if entity in (cert.HypermeshLease,cert.HypermeshJob):return uuid.uuid4() if state.live else None
            raise AssertionError(entity)
        def add(self,row):
            if isinstance(row,cert.HypermeshOnboardingRun):state.runs[row.id]=row
            else:state.records.append(row)
        async def commit(self):state.commits+=1
        async def rollback(self):pass
    async def auth(session,tid,digest,body,**kwargs):
        if tid!=state.tid or body.device_id!=state.device.id or body.request_id!=state.registration_id:
            raise HTTPException(401,'identity mismatch')
        return state.device,dict(class_available=True,path_a_state=getattr(state, 'intake_state', 'pending'))
    async def guc(*args):pass
    async def program(*args,**kwargs):
        assert kwargs['expected_runtime']==state.reference_runtime
        return state.program
    async def snapshot(session, tenant, profile, defaults):
        assert tenant == state.tid
        assert profile["measurement_protocol"] in (native.PROTOCOL, native.VULKAN_PROTOCOL)
        return getattr(state, "certification_policy", defaults)
    monkeypatch.setattr(native, "snapshot_policy", snapshot)
    monkeypatch.setattr(cert,'get_session_maker',lambda:Session)
    monkeypatch.setattr(cert,'set_current_tenant_id_guc',guc)
    monkeypatch.setattr(cert,'authenticated_snapshot',auth)
    monkeypatch.setattr(cert,'require_tenant_id',lambda r:uuid.UUID(r.headers['X-Tenant-ID']))
    monkeypatch.setattr(cert,'certification_program',program)
    app=FastAPI();app.state.program_client=object();app.state.hm_store=SimpleNamespace(shared_capacity=None);app.include_router(native.router,prefix='/api/v1')
    state.app = app
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://plane.test',
            headers={'X-Tenant-ID':str(state.tid),'Authorization':'Bearer hm_dev_'+'s'*32}) as client:
        yield client

BASE='/api/v1/hypermesh/agent/onboarding/native-certification'

async def plan(client,state):
    state.body.update(environment_hash='sha256:'+'e'*64,hardware_fingerprint='f'*64)
    response=await client.post(BASE+'/plan',json=state.body)
    assert response.status_code==200,response.text
    return response.json()


async def test_automatic_native_plan_requires_inventory_without_shape_approval(native_client, state, monkeypatch):
    from hypermesh_service import certification_shape_registry as registry

    signature = "sha256:" + "a" * 64
    state.device.hardware_shape_signature = None
    permitted = False

    async def approved(session, tenant, reported):
        assert tenant == state.tid and reported == signature
        return permitted

    monkeypatch.setattr(registry, "approved_in_session", approved)
    body = {**state.body, "environment_hash": "sha256:" + "e" * 64,
            "hardware_fingerprint": "f" * 64, "automatic": True}
    blocked = await native_client.post(BASE + "/plan", json=body)
    assert blocked.status_code == 409
    assert not state.runs
    state.device.hardware_shape_signature = signature
    accepted = await native_client.post(BASE + "/plan", json=body)
    assert accepted.status_code == 200, accepted.text
    run = state.runs[uuid.UUID(accepted.json()["run_id"])]
    assert run.agent_claim_id == run.id
    assert run.manifest["hardware_shape_signature"] == signature
    assert run.manifest["certification_policy"] == native.native_policy_defaults()
    state.certification_policy = {**native.native_policy_defaults(), "decode_lower_tolerance": 0.20}
    duplicate = await native_client.post(BASE + "/plan", json={**body, "run_id": str(uuid.uuid4())})
    assert duplicate.status_code == 409
    assert run.state == "planned"
    retry = await native_client.post(BASE + "/plan", json=body)
    assert retry.status_code == 200, retry.text
    assert retry.json()["manifest"]["certification_policy"] == native.native_policy_defaults()


def submission(state,run):
    start=datetime.now(UTC)-timedelta(seconds=4)
    # Test wall time is controlled at the run, rather than pretending old
    # measurements were obtained after a real live planning request.
    state.runs[uuid.UUID(run['run_id'])].created_at=start-timedelta(seconds=1)
    return {**{k:v for k,v in state.body.items() if k not in ('environment_hash','hardware_fingerprint')},
        'manifest_sha256':run['manifest_sha256'],'evidence':{
            'environment_hash':'sha256:'+'e'*64,'hardware_fingerprint':'f'*64,
            'file_hash':state.program['file_hash'],'runtime_sha256':'b'*64,'collector_commit':'d'*40,
            'os':'darwin','arch':'arm64','started_at':start.isoformat(),
            'completed_at':(start+timedelta(seconds=3)).isoformat(),'cleanup_complete':True,'physical_acceptance':False,
            'samples':[{'captured_at':(start+timedelta(seconds=i)).isoformat(),
                'elapsed_ms':900,'average_ns':800000000.0,'prompt_tokens':0,'depth_tokens':4064,
                'generated_tokens':32,'gpu_layers':99,'device':'MTL0','backend':'metal'} for i in range(3)]}}


async def test_native_receipt_is_atomic_inventory_bound_and_paused(native_client,state):
    state.program['decode_tok_s']=40
    run=await plan(native_client,state)
    assert state.device.path_b_state=='uncertified'
    body=submission(state,run)
    result=await native_client.post(BASE+'/result',json=body)
    assert result.status_code==200,result.text
    assert result.json()['state']=='passed' and result.json()['selling_allowed'] is False
    assert state.device.sell_state=='paused'
    assert state.device.certified_environment_hash==state.device.observed_environment_hash
    job=next(r for r in state.records if isinstance(r,cert.HypermeshJob))
    score=next(r for r in state.records if isinstance(r,native.HypermeshScorecard))
    assert job.id==score.certification_job_id==uuid.UUID(run['run_id'])
    assert job.result_effects_completed_at==score.recorded_at==state.device.last_path_b_at
    assert score.decode_tok_s==40 and not score.sustained
    again=await native_client.post(BASE+'/result',json=body)
    assert again.status_code==200 and len(state.records)==2
    changed=copy.deepcopy(body);changed['evidence']['samples'][0]['elapsed_ms']=899
    assert (await native_client.post(BASE+'/result',json=changed)).status_code==409


@pytest.mark.parametrize("sell_state", ["n/a", "selling", "paused", "draining"])
async def test_native_failing_band_records_failure_without_certificate(native_client, state, sell_state):
    state.device.sell_state = sell_state
    state.device.reboot_required = sell_state in ("selling", "draining")
    run=await plan(native_client,state)
    response=await native_client.post(BASE+'/result',json=submission(state,run))
    assert response.status_code==200 and response.json()['state']=='failed'
    assert state.device.path_b_state=='uncertified' and state.device.certified_environment_hash is None
    assert state.device.sell_state == sell_state


@pytest.mark.parametrize('mutation', ['old','overlap','context','runtime','inventory','epoch','hardware','collector','device','missing','nan','lease','hold','changed-reference','changed-policy','replay-device','replay-tenant'])
async def test_native_rejects_incomplete_or_unbound_evidence(native_client,state,monkeypatch,mutation):
    state.program['decode_tok_s']=40
    run=await plan(native_client,state);body=submission(state,run);e=body['evidence']
    if mutation=='old':e['started_at']=(datetime.now(UTC)-timedelta(days=1)).isoformat()
    if mutation=='overlap':e['samples'][1]['captured_at']=e['samples'][0]['captured_at']
    if mutation=='context':e['samples'][0]['depth_tokens']=512
    if mutation=='runtime':e['runtime_sha256']='a'*64
    if mutation=='inventory':state.device.observed_environment_hash='sha256:'+'a'*64
    if mutation=='epoch':state.device.environment_changed_at=datetime.now(UTC)+timedelta(seconds=1)
    if mutation=='hardware':e['hardware_fingerprint']='a'*64
    if mutation=='collector':e['collector_commit']='a'*40
    if mutation=='device':e['samples'][0]['device']='CPU'
    if mutation=='missing':e['samples'].pop()
    if mutation=='nan':e['samples'][0]['average_ns']='NaN'
    if mutation=='lease':state.live=True
    if mutation=='hold':state.device.owner_close_requested_at = datetime.now(UTC)
    if mutation=='changed-reference':state.program['decode_tok_s']=20
    if mutation=='changed-policy':monkeypatch.setenv('HYPERMESH_NATIVE_METAL_POLICY','{}')
    if mutation=='replay-device':body['device_id']=str(uuid.uuid4())
    if mutation=='replay-tenant':native_client.headers['X-Tenant-ID']=str(uuid.uuid4())
    response=await native_client.post(BASE+'/result',json=body)
    assert response.status_code in (401,409,422),response.text
    assert state.device.certified_environment_hash is None and not state.records


@pytest.mark.parametrize('case',['class','runtime','policy','thermal','busy'])
async def test_native_plan_refuses_unsupported_policy(native_client,state,monkeypatch,case):
    if case=='class':state.device.class_id='nx-volume'
    if case=='runtime':state.entry.runtime='nvidia'
    if case=='thermal':state.program['thermal_c']=65.0
    if case=='policy':monkeypatch.delenv('HYPERMESH_NATIVE_METAL_POLICY')
    if case=='busy':state.other_pending=True
    state.body.update(environment_hash='sha256:'+'e'*64,hardware_fingerprint='f'*64)
    response=await native_client.post(BASE+'/plan',json=state.body)
    assert response.status_code==409 and not state.runs

@pytest.mark.parametrize('runtime,verified', [(native.PROTOCOL,True),('nvidia',True),(native.PROTOCOL,False)])
async def test_native_reference_requires_its_own_verified_protocol(state,monkeypatch,runtime,verified):
    from hypermesh_service.program_client import HttpProgramClient
    from hypermesh_service.onboarding_program import certification_program
    monkeypatch.delenv('AIUDITOR_REQUIRED_WRITER',raising=False)
    def handler(request):
        assert request.headers['X-Internal-Token']=='test-program-reader'
        assert request.headers['X-Tenant-ID']==str(state.tid)
        if request.url.path.endswith('/meta'):return httpx.Response(200,json={'role':'global','writer':'market'})
        row={'tenant_id':str(state.tid),'class_id':native.CLASS,'catalog_id':'model'}
        if request.url.path.endswith('/suite'):return httpx.Response(200,json=[{**row,'id':str(uuid.uuid4()),'pack_id':'pack-v1'}])
        return httpx.Response(200,json=[{**row,'measurement_verified':verified,'fit':True,'runtime':runtime,
            'file_hash':state.program['file_hash'],'context':4096,'decode_tok_s':40.0,'thermal_c':None}])
    client=HttpProgramClient('https://aiuditor.test',internal_token='test-program-reader',transport=httpx.MockTransport(handler))
    if runtime==native.PROTOCOL and verified:
        assert (await certification_program(client,tenant_id=state.tid,class_id=native.CLASS,
            nonce=state.body['nonce'],expected_runtime=native.PROTOCOL))['decode_tok_s']==40
    else:
        with pytest.raises(HTTPException):
            await certification_program(client,tenant_id=state.tid,class_id=native.CLASS,
                nonce=state.body['nonce'],expected_runtime=native.PROTOCOL)


async def test_native_retry_requires_own_failed_run(native_client,state):
    run=await plan(native_client,state)
    assert (await native_client.post(BASE+'/result',json=submission(state,run))).json()['state']=='failed'
    state.body['run_id']=str(uuid.uuid4())
    state.program['decode_tok_s']=40.0
    run=await plan(native_client,state)
    assert (await native_client.post(BASE+'/result',json=submission(state,run))).json()['state']=='passed'
    state.device.path_b_state='suspended'
    state.device.last_path_b_at=datetime.now(UTC)
    state.body['run_id']=str(uuid.uuid4())
    assert (await native_client.post(BASE+'/plan',json=state.body)).status_code==409


async def test_native_completed_retry_needs_no_live_reference_or_policy(native_client,state,monkeypatch):
    state.program['decode_tok_s']=40.0
    run=await plan(native_client,state);body=submission(state,run)
    assert (await native_client.post(BASE+'/result',json=body)).json()['state']=='passed'
    accepted=state.device.last_path_b_at
    async def unavailable(*args,**kwargs):raise AssertionError('completed retry read the program')
    monkeypatch.setattr(cert,'certification_program',unavailable)
    monkeypatch.delenv('HYPERMESH_NATIVE_METAL_POLICY')
    assert (await native_client.post(BASE+'/result',json=body)).json()['state']=='passed'
    assert state.device.last_path_b_at==accepted and len(state.records)==2


async def test_native_changed_workload_can_supersede_pending_plan(native_client,state):
    old=await plan(native_client,state)
    state.body['run_id']=str(uuid.uuid4())
    state.program['decode_tok_s']=40.0
    fresh=await plan(native_client,state)
    retired=state.runs[uuid.UUID(old['run_id'])]
    assert retired.state=='cancelled' and retired.evidence['superseded_by']==fresh['run_id']
    assert state.device.certified_environment_hash is None
    body=submission(state,old)
    body['run_id']=old['run_id']
    assert (await native_client.post(BASE+'/result',json=body)).status_code==409

async def test_first_metal_reference_publishes_with_shape_approval_without_issuing_certificate(native_client, state, monkeypatch):
    from hypermesh_service import lab_qualification as lab
    from hypermesh_service.program_client import HttpProgramClient

    app = native_client._transport.app
    app.include_router(lab.router, prefix="/api/v1")
    monkeypatch.setattr(lab, "operator", lambda _: (state.tid, "program-operator"))

    async def program(*args, **kwargs):
        assert kwargs["expected_runtime"] == native.PROTOCOL
        return state.program

    published = []

    async def publish(_client, **fields):
        published.append(fields)
        return len(published) > 1

    monkeypatch.setattr(lab, "certification_program", program)
    monkeypatch.setattr(HttpProgramClient, "record_envelope", publish)
    app.state.program_client = HttpProgramClient("https://aiuditor.test", internal_token="fixture")
    from hypermesh_service import certification_shape_registry as registry
    state.device.hardware_shape_signature = "sha256:" + "a"*64

    async def approved(*_):
        return True

    monkeypatch.setattr(registry, "approved_in_session", approved)
    state.entry.admission_id = None
    state.entry.origin = "seed"
    state.entry.certified = False

    state.entry.image_ref = None
    state.entry.quant = "Q4_K_M"
    state.entry.advertised_context = 4096
    state.device.host_name = "macmini-1"
    state.program["missing_baseline"] = True
    state.body["first_reference"] = True
    run = await plan(native_client, state)
    assert run["manifest"]["purpose"] == native.QUALIFICATION
    assert run["manifest"]["decode_tok_s"] == 0
    body = submission(state, run)
    body.pop("first_reference")
    first = await native_client.post(BASE + "/result", json=body)
    assert first.status_code == 503
    saved = state.runs[uuid.UUID(run["run_id"])]
    completed_at = saved.completed_at
    assert saved.state == "passed" and saved.approved_at is None
    result = await native_client.post(BASE + "/result", json=body)
    assert result.status_code == 200, result.text
    assert saved.completed_at == completed_at
    assert published[0] == published[1]
    assert lab.review_row(saved)["evidence"]["summary"]["decode_tok_s"] == 40
    assert saved.approved_at is not None
    assert state.device.certified_environment_hash is None
    assert state.device.path_b_state == "uncertified"
    assert state.records == []
    replay = await native_client.post(BASE + "/result", json=body)
    assert replay.status_code == 200
    body["evidence"]["samples"][0]["elapsed_ms"] -= 1
    assert (await native_client.post(BASE + "/result", json=body)).status_code == 409
    assert len(published) == 2
    assert published[0]["if_absent"] is True
    assert published[0]["runtime"] == native.PROTOCOL
    assert published[0]["decode_tok_s"] == 40
    assert state.device.path_a["intake_result"] == "accepted"
    assert state.device.path_b_state == "uncertified" and state.device.sell_state == "paused"
    assert state.entry.certified is False

@pytest.mark.parametrize("class_id", sorted(native.VULKAN_CLASSES - {"amd-halo-vulkan-lab"}))
async def test_vulkan_rate_requires_amd_class_and_vulkan_report(native_client, state, class_id):
    result = await plan(native_client, state)
    payload = submission(state, result)["evidence"]
    payload.update(os="linux", arch="amd64")
    for sample in payload["samples"]:
        sample.update(backend="vulkan", device="Vulkan0")
    run = state.runs[uuid.UUID(result["run_id"])]
    run.manifest = {**run.manifest, "class_id": class_id, "measurement_protocol": native.VULKAN_PROTOCOL,
                    "os": "linux", "arch": "amd64", "device": "Vulkan0"}
    import json
    report = native.VulkanReport.model_validate_json(json.dumps(payload))
    assert native.native_rates(run, report, datetime.now(UTC)) == [40, 40, 40]

    run.manifest["class_id"] = "amd-halo-vulkan-lab"
    with pytest.raises(HTTPException, match="does not bind the physical GPU class"):
        native.native_rates(run, report, datetime.now(UTC))
    run.manifest["hardware_class_id"] = class_id
    assert native.native_rates(run, report, datetime.now(UTC)) == [40, 40, 40]

    run.manifest["class_id"] = native.CLASS
    with pytest.raises(HTTPException, match="protocol does not match"):
        native.native_rates(run, report, datetime.now(UTC))

@pytest.mark.parametrize("alias,class_id", native.HALO_CLASSES.items())
@pytest.mark.parametrize("owner_install,first_reference,shape_approved", [
    (False, False, False), (True, False, False), (True, True, False), (True, True, True),
])
async def test_halo_requires_reservation_before_dispatch_and_result(
    native_client, state, monkeypatch, alias, class_id, owner_install, first_reference, shape_approved,
):
    import json

    state.device.host_name = alias.upper() if owner_install else alias
    state.device.serial = (f"installation:{state.registration_id}" if owner_install else f"managed-fleet:shared:{alias}")
    state.device.class_id = state.entry.class_id = native.HALO_TEST_CLASS if owner_install else class_id
    if owner_install:
        monkeypatch.setenv("HYPERMESH_HALO_VULKAN_TEST_FIXTURE", "1")
    state.entry.runtime = state.reference_runtime = native.VULKAN_PROTOCOL
    state.entry.admission_id = None
    state.entry.origin = "seed"
    state.entry.image_ref = None
    state.program["decode_tok_s"] = 40
    if first_reference:
        state.program["missing_baseline"] = True
        state.body["first_reference"] = True
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
        state.entry.quant = "Q4_K_M"
    monkeypatch.setenv("HYPERMESH_NATIVE_VULKAN_POLICY", json.dumps({
        class_id: {"runtime_sha256": "b" * 64, "collector_commit": "d" * 40},
    }))
    state.body.update(environment_hash="sha256:" + "e" * 64, hardware_fingerprint="f" * 64)
    from unittest.mock import Mock
    from hypermesh_service import certification_shape_registry as registry
    from hypermesh_service.program_client import HttpProgramClient

    program_client = Mock(spec=HttpProgramClient)
    program_client.record_envelope.return_value = True
    state.app.state.program_client = program_client
    if first_reference:
        state.body["automatic"] = not shape_approved
        state.device.hardware_shape_signature = "sha256:" + "a" * 64
        state.device.enrolled = True
        state.device.archived_at = None
        state.device.path_a = {"identity": str(state.registration_id), "intake_result": "pending"}

        async def approved(session, tenant, signature):
            return shape_approved and tenant == state.tid and signature == state.device.hardware_shape_signature

        monkeypatch.setattr(registry, "approved_in_session", approved)
    if first_reference and not shape_approved:
        discovery = await native_client.post(BASE + "/plan", json={**state.body, "first_reference": False})
        assert discovery.status_code == 409
        assert discovery.json()["detail"] == "Native benchmark reference required"
        assert not state.runs
    blocked = await native_client.post(BASE + "/plan", json=state.body)
    assert blocked.status_code == 503, blocked.text
    assert len(state.runs) == 1
    calls = []

    async def reservation(tenant, device, run, *, reserve):
        assert state.runs[run].state == "planned" and state.commits > 0
        calls.append((tenant, device, run, reserve))

    state.app.state.hm_store.shared_capacity = SimpleNamespace(
        devices={(state.tid, state.device.id)}, certification_reservation=reservation,
    )
    dispatched = await plan(native_client, state)
    body = submission(state, dispatched)
    body.pop("first_reference", None)
    body.pop("automatic", None)
    body["evidence"].update(os="linux", arch="amd64")
    for sample in body["evidence"]["samples"]:
        sample.update(backend="vulkan", device="Vulkan0")
    if first_reference:
        program_client.record_envelope.return_value = False
    response = await native_client.post(BASE + "/result", json=body)
    run_id = uuid.UUID(dispatched["run_id"])
    if first_reference:
        assert response.status_code == 503, response.text
        saved = state.runs[run_id]
        assert saved.state == "passed" and saved.approved_at is None
        completed_at, committed = saved.completed_at, state.commits
        initial = program_client.record_envelope.await_args.kwargs

        async def publish(**fields):
            assert fields == initial
            assert state.commits >= committed
            state.program.pop("missing_baseline")
            state.program["baseline_source"] = {
                "lab_origin": "qualification", "lab_job_id": str(run_id),
                "lab_device_id": str(state.device.id),
                "binding_sha256": dispatched["manifest_sha256"],
            }
            return True

        program_client.record_envelope.side_effect = publish
        normal_body = {**state.body, "first_reference": False, "automatic": True,
                       "run_id": str(uuid.uuid4())}
        certification = await native_client.post(BASE + "/plan", json=normal_body)
        assert certification.status_code == 200, certification.text
        assert certification.json()["manifest"]["purpose"] == native.CERTIFICATION
        assert saved.completed_at == completed_at
        assert calls.pop() == (state.tid, state.device.id, uuid.UUID(normal_body["run_id"]), True)
        assert program_client.record_envelope.await_count == 2

        # A saved run left pending after a lost response must not block plans
        # once AIuditor has the reference, even if the old collector rotated.
        approved_at, saved.approved_at = saved.approved_at, None
        monkeypatch.setenv("HYPERMESH_NATIVE_VULKAN_POLICY", json.dumps({
            class_id: {"runtime_sha256": "b" * 64, "collector_commit": "c" * 40},
        }))
        reserved = state.runs[uuid.UUID(normal_body["run_id"])]
        reserved.state = "cancelled"
        current_body = {**normal_body, "run_id": str(uuid.uuid4())}
        current = await native_client.post(BASE + "/plan", json=current_body)
        assert current.status_code == 200, current.text
        assert current.json()["manifest"]["collector_commit"] == "c" * 40
        assert program_client.record_envelope.await_count == 2
        assert calls.pop() == (state.tid, state.device.id, uuid.UUID(current_body["run_id"]), True)
        saved.approved_at = approved_at
    else:
        assert response.status_code == 200, response.text
    assert calls == [(state.tid, state.device.id, run_id, flag) for flag in (True, False)]
    if first_reference:
        from hypermesh_service.lab_qualification import reviewed_summary

        run = state.runs[run_id]
        assert run.evidence["native"]["cleanup_complete"] is True
        assert reviewed_summary(run)["decode_tok_s"] == 40
        assert state.device.path_b_state == "uncertified"
        assert not any(isinstance(record, cert.HypermeshJob) for record in state.records)
        assert run.approved_at >= run.completed_at
        assert state.device.path_a["intake_result"] == "accepted"
        fields = program_client.record_envelope.await_args.kwargs
        assert fields["if_absent"] is True
        assert fields["lab_job_id"] == run_id
        assert fields["decode_tok_s"] == 40
    else:
        job = next(record for record in state.records if isinstance(record, cert.HypermeshJob))
        assert job.id == run_id and job.runtime == native.VULKAN_PROTOCOL
        assert job.result_effects_completed_at == state.runs[run_id].completed_at
        assert state.runs[run_id].evidence["cleanup_complete"] is True
    assert (await native_client.post(BASE + "/result", json=body)).status_code == 200
    assert len(calls) == 2


@pytest.mark.parametrize("alias,bootstrap,renewal", [(None, False, False)] + [
    (alias, bootstrap, renewal) for alias in native.HALO_CLASSES
    for bootstrap, renewal in ((False, False), (True, False), (False, True))
])
async def test_halo_uses_published_test_collector_and_preserves_hold(
    native_client, state, monkeypatch, alias, bootstrap, renewal,
):
    import json
    from unittest.mock import AsyncMock
    from hypermesh_service import certification_shape_registry as registry

    state.device.host_name = "HALO395-1"
    state.device.serial = f"installation:{state.registration_id}"
    state.device.class_id = state.entry.class_id = native.HALO_TEST_CLASS
    if alias:
        from hypermesh_service import machine_identity, managed_lab_fixture
        state.device.path_a = {"intake_result": "accepted"}
        state.body["request_id"] = str(state.device.id)
        state.device.observed_environment_hash = "sha256:" + "e" * 64
        state.device.environment_changed_at = datetime.now(UTC)
        monkeypatch.setattr(managed_lab_fixture, "matches", lambda row: row is state.device)
        access = AsyncMock(return_value=False)
        monkeypatch.setattr(machine_identity, "access_allowed", access)
        monkeypatch.setattr(machine_identity, "legacy_snapshot", AsyncMock())
        state.device.lab = True
        state.device.admin_selling_hold = state.device.leaser_selling_hold = False
        state.device.host_name = alias.upper()
        state.device.serial = "managed-fleet:shared:" + alias
        state.device.class_id = state.entry.class_id = native.HALO_CLASSES[alias]
        state.device.path_a["identity"] = state.device.serial
        state.program["catalog_id"] = state.entry.catalog_id = "native-llama-3.1-8b-q4-" + state.device.class_id
        state.entry.quant = "Q4_K_M"
        if bootstrap:
            from unittest.mock import Mock
            from hypermesh_service.program_client import HttpProgramClient
            state.program["missing_baseline"] = True
            client = Mock(spec=HttpProgramClient)
            client.record_envelope.return_value = True
            state.app.state.program_client = client
    state.device.sell_state = "draining"
    state.device.reboot_required = not renewal
    if renewal:
        state.device.sell_state = "selling"
        state.device.path_b_state = "green"
        state.device.last_path_b_at = datetime.now(UTC)
        state.device.certified_environment_hash = None
    state.device.hardware_shape_signature = "sha256:" + "a" * 64
    state.entry.runtime = state.reference_runtime = native.VULKAN_PROTOCOL
    state.entry.admission_id = None
    state.entry.origin = "seed"
    state.entry.image_ref = None
    state.program["decode_tok_s"] = 40
    state.body.update(automatic=True, environment_hash="sha256:" + "e" * 64,
                      hardware_fingerprint="f" * 64)
    monkeypatch.setenv("HYPERMESH_HALO_VULKAN_TEST_FIXTURE", "1")
    monkeypatch.setenv("HYPERMESH_NATIVE_VULKAN_POLICY", json.dumps({
        native.HALO_CLASSES[alias or "halo395-1"]: {"runtime_sha256": "b" * 64, "collector_commit": "d" * 40},
    }))
    monkeypatch.setattr(registry, "approved_in_session", AsyncMock(return_value=True))
    release = AsyncMock(return_value={"build": 217, "commit": "c" * 40})
    state.app.state.agent_updates = SimpleNamespace(source=SimpleNamespace(public_index=release))
    health = SimpleNamespace(build_number=216, build_channel="test", build_commit="e" * 40,
                             received_at=datetime.now(UTC))
    store = state.app.state.hm_store
    store.device_health_for = lambda tenant: {state.device.id: health}
    reservation = AsyncMock()
    clear = AsyncMock(return_value=True)
    store.shared_capacity = SimpleNamespace(
        maintenance_clear=clear, devices={(state.tid, state.device.id)}, certification_reservation=reservation,
    )

    if alias:
        assert (await native_client.post(BASE + "/plan", json=state.body)).status_code == 401
        native_client.headers["Authorization"] = f"Bearer hm_msi_{state.device.id}." + "a" * 43
        assert (await native_client.post(BASE + "/plan", json=state.body)).status_code == 401
        access.return_value = True
        if renewal:
            first = await native_client.post(BASE + "/plan", json={**state.body, "first_reference": True})
            assert first.status_code == 409 and not state.runs
            stale = await native_client.post(BASE + "/plan", json={**state.body, "environment_hash": "sha256:" + "f"*64})
            assert stale.status_code == 409 and not state.runs
        manual = await native_client.post(BASE + "/plan", json={**state.body, "automatic": False})
        assert manual.status_code == 409 and not state.runs
        state.device.admin_selling_hold = True
        assert (await native_client.post(BASE + "/plan", json=state.body)).status_code == 409
        state.device.admin_selling_hold = False
    outdated = await native_client.post(BASE + "/plan", json=state.body)
    assert outdated.status_code == 409 and not state.runs
    reservation.assert_not_awaited()

    health.build_number, health.build_commit = 217, "c" * 40
    if alias:
        for failure in (None, HTTPException(503, "capacity unavailable")):
            clear.side_effect = failure
            clear.return_value = False
            held = await native_client.post(BASE + "/plan", json=state.body)
            assert held.status_code == 409 and not state.runs
            assert held.json()["detail"] == "Wait for shared TEST maintenance release"
            clear.assert_awaited_with(state.tid, state.device.id)
            reservation.assert_not_awaited()
        clear.side_effect = None
        clear.return_value = True
    if bootstrap:
        state.program["unverified_baseline"] = True
        assert (await native_client.post(BASE + "/plan", json=state.body)).status_code == 409
        state.program.pop("unverified_baseline")
        needed = await native_client.post(BASE + "/plan", json=state.body)
        assert needed.status_code == 409 and "reference required" in needed.text
        state.body["first_reference"] = True
    assigned = await plan(native_client, state)
    assert assigned["manifest"]["collector_commit"] == "c" * 40
    assert assigned["manifest"]["runtime_sha256"] == "b" * 64
    release.return_value = {"build": 218, "commit": "g" * 40}
    replay = await plan(native_client, state)
    assert replay["manifest"] == assigned["manifest"]
    assert release.await_count == (4 if bootstrap else 2)

    body = submission(state, assigned)
    body.pop("automatic")
    body.pop("first_reference", None)
    body["evidence"].update(os="linux", arch="amd64", collector_commit="c" * 40)
    for sample in body["evidence"]["samples"]:
        sample.update(backend="vulkan", device="Vulkan0")
    if alias:
        assert assigned["request_id"] == str(state.device.id)
        assert state.runs[uuid.UUID(assigned["run_id"])].registration_id is None
        access.return_value = False
        assert (await native_client.post(BASE + "/result", json=body)).status_code == 401
        access.return_value = True
    result = await native_client.post(BASE + "/result", json=body)
    assert result.status_code == 200 and result.json()["state"] == "passed", result.text
    if bootstrap:
        assert state.device.path_b_state != "green" and state.device.reboot_required
        fields = client.record_envelope.await_args.kwargs
        assert fields["if_absent"] and fields["class_id"] == state.device.class_id
        assert fields["catalog_id"] == state.entry.catalog_id
        state.program.pop("missing_baseline")
        state.body.pop("first_reference")
        state.body["run_id"] = str(uuid.uuid4())
        release.return_value = {"build": 217, "commit": "c" * 40}
        certificate = await plan(native_client, state)
        assert certificate["manifest"]["purpose"] == native.CERTIFICATION
        retry = submission(state, certificate)
        retry.pop("automatic")
        retry["evidence"].update(os="linux", arch="amd64", collector_commit="c" * 40)
        for sample in retry["evidence"]["samples"]:
            sample.update(backend="vulkan", device="Vulkan0")
        issued = await native_client.post(BASE + "/result", json=retry)
        assert issued.status_code == 200, issued.text
    assert state.device.path_b_state == "green"
    assert state.device.reboot_required == (not renewal)
    assert state.device.sell_state == ("selling" if renewal else "draining")
    if renewal:
        from hypermesh_service.recertification import certification_current
        assert certification_current(state.device)
        assert (await native_client.post(BASE + "/result", json=body)).status_code == 200
    assert reservation.await_args.kwargs == {"reserve": False}


def test_reboot_requires_current_environment_and_recent_pass():
    from hypermesh_service.recertification import CERT_MAX_AGE, reboot_certification_current

    now = datetime.now(UTC)
    device = SimpleNamespace(path_b_state="green", observed_environment_hash="current",
                             certified_environment_hash="current", last_path_b_at=now)
    assert reboot_certification_current(device, now=now)
    assert not reboot_certification_current(device, now=now + CERT_MAX_AGE)
    assert not reboot_certification_current(device, now=now - timedelta(seconds=1))
    device.observed_environment_hash = "changed"
    assert not reboot_certification_current(device, now=now)


@pytest.mark.parametrize("hardware", native.VULKAN_HARDWARE_CLASSES)
async def test_reviewed_halo_catalog_is_separate_and_never_overwrites(hardware):
    from unittest.mock import AsyncMock, Mock
    from hypermesh_service import benchmark_fixture as fixture
    draft = next(row for row in fixture.initial_drafts() if row["classes"] == [hardware])
    session = Mock(execute=AsyncMock(), scalar=AsyncMock(return_value=None))
    tenant = uuid.uuid4()
    await fixture.native_catalog(session, tenant, SimpleNamespace(**draft))
    entry = session.add.call_args.args[0]
    assert entry.runtime == native.VULKAN_PROTOCOL and entry.image_ref is None and not entry.certified
    device = SimpleNamespace(class_id=hardware)
    native.check_machine_catalog(device, entry.catalog_id)
    with pytest.raises(HTTPException):
        native.check_machine_catalog(device, draft["model_id"])
    session.scalar.return_value = entry
    await fixture.native_catalog(session, tenant, SimpleNamespace(**draft))
    session.add.assert_called_once()
    entry.file_hash = "changed"
    with pytest.raises(HTTPException):
        await fixture.native_catalog(session, tenant, SimpleNamespace(**draft))
