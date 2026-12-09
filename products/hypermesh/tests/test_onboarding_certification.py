"""Frozen certification, identity isolation and guarded startup authority."""
from __future__ import annotations
import copy
import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import create_engine, text
from sqlalchemy.exc import SQLAlchemyError

from hypermesh_service import onboarding_certification as cert
from hypermesh_service.program_client import HttpProgramClient
from hypermesh_service.onboarding_program import certification_program


@pytest.mark.parametrize(("kind", "timed", "job_lease", "live_lease", "blocker"), [
    ("sell_pause", False, False, False, None),
    ("sell_pause", True, False, False, "selling command is still queued"),
    ("sell_pause", False, True, False, "selling command is still queued"),
    ("compact_cert", False, False, False, "pending compact_cert agent job"),
    ("sell_pause", False, False, True, "active lease to end"),
])
async def test_inactive_onboarding_preserves_queued_pause(kind, timed, job_lease, live_lease, blocker):
    tenant_id, device_id, job_id, lease_id = (uuid.uuid4() for _ in range(4))
    with create_engine("sqlite://").begin() as connection:
        connection.execute(text(
            "CREATE TABLE hypermesh_jobs (id TEXT, tenant_id TEXT, device_id TEXT, status TEXT, "
            "kind TEXT, until DATETIME, lease_id TEXT)"
        ))
        connection.execute(text(
            "CREATE TABLE hypermesh_leases (id TEXT, tenant_id TEXT, device_id TEXT, status TEXT)"
        ))
        connection.execute(text(
            "INSERT INTO hypermesh_jobs VALUES (:id, :tenant, :device, 'pending', :kind, :until, :lease)"
        ), {
            "id": job_id.hex, "tenant": tenant_id.hex, "device": device_id.hex, "kind": kind,
            "until": datetime.now(UTC) if timed else None, "lease": lease_id.hex if job_lease else None,
        })
        if live_lease:
            connection.execute(text(
                "INSERT INTO hypermesh_leases VALUES (:id, :tenant, :device, 'active')"
            ), {"id": lease_id.hex, "tenant": tenant_id.hex, "device": device_id.hex})

        async def scalar(statement):
            return connection.scalar(statement)

        session = SimpleNamespace(scalar=scalar)
        if blocker:
            with pytest.raises(HTTPException, match=blocker) as exc:
                await cert.no_jobs_or_leases(session, tenant_id, device_id)
            assert exc.value.status_code == 409
        else:
            await cert.no_jobs_or_leases(session, tenant_id, device_id)
        assert connection.scalar(text("SELECT status FROM hypermesh_jobs")) == "pending"

@pytest.fixture(autouse=True)
def _approved_runtime_repositories(monkeypatch):
    monkeypatch.setenv(
        "HYPERMESH_RUNTIME_IMAGE_REPOSITORIES",
        '["registry.test/runtime","ghcr.io/hyperme-sh/llama-runtime"]',
    )


@pytest.fixture
def state():
    tid, device_id, registration_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    program = {"suite_id":"pack-v1", "catalog_id":"model", "file_hash":"sha256:"+"a"*64,
               "context_tokens":4096, "decode_tok_s":10.0, "thermal_c":None}
    entry = SimpleNamespace(class_id="agx-large", catalog_id="model", file_hash=program["file_hash"],
        runtime="nvidia", format="gguf", quant="Q4_K_M", image_ref="registry.test/runtime:v1-test",
        size_bytes=1234, advertised_context=4096,
        onboarding_source_ref="bartowski/model@"+"a"*40+"/model.gguf")
    device = SimpleNamespace(id=device_id, host_name="agx64-1", tenant_id=tid, class_id="agx-large", sell_state="paused",
        path_b_state="uncertified", loaded_instance_state="none", loaded_catalog_id=None,
        lab=False, last_path_b_at=None, last_image_hash=None,
        enrolled=True, archived_at=None, path_a={"intake_result":"pending", "identity":str(registration_id)},
        device_secret_hash=hashlib.sha256(("hm_dev_"+"s"*32).encode()).hexdigest())
    return SimpleNamespace(tid=tid, device=device, registration_id=registration_id,
        program=program, entry=entry, runs={}, commits=0, fail_commit=False, hold=False,
        subject="owner", owner="owner", org=uuid.uuid4(), live=False,
        body={"protocol_version":1,"request_id":str(registration_id),"device_id":str(device_id),
              "run_id":str(uuid.uuid4()),"nonce":secrets.token_hex(32)})

@pytest.fixture
async def client(state, monkeypatch):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["registry.test/runtime"]')
    class Session:
        async def __aenter__(self):
            self.before=(copy.deepcopy(state.runs),copy.deepcopy(vars(state.device)),copy.deepcopy(vars(state.entry)))
            return self
        async def __aexit__(self,*args): pass
        async def scalar(self, stmt):
            entity=stmt.column_descriptions[0]["entity"]
            if entity is cert.HypermeshOnboardingRun:
                params=stmt.compile().params
                if "lab-qualification-v1" in params.values() and "passed" in params.values():
                    return next((v for v in state.runs.values() if v.manifest.get("purpose") == "lab-qualification-v1" and v.state == "passed" and v.approved_at), None)
                if "lab-qualification-v1" in params.values() and "measurement_protocol" in params.values() and "planned" not in params.values():
                    return next((v for v in reversed(list(state.runs.values()))
                                 if v.manifest.get("purpose") == "lab-qualification-v1"
                                 and not v.manifest.get("measurement_protocol")), None)
                if "automatic" in params.values():
                    return next((v for v in reversed(list(state.runs.values())) if v.manifest.get("automatic")),None)
                if "failed" in params.values():
                    return next((v for v in state.runs.values() if v.state == "failed" and v.completed_at == state.device.last_path_b_at), None)
                return next((v for k,v in state.runs.items() if k in params.values()
                             and state.tid in params.values()),None)
            if entity is cert.HypermeshDevice: return state.device
            if entity is cert.HypermeshCatalogEntry: return state.entry
            if entity is cert.HypermeshHostRegistration:
                return SimpleNamespace(id=state.registration_id, owner_sub=state.owner,
                    host_org_id=state.org, state=getattr(state,"registration_state","completed"),
                    device_id=state.device.id, decided_at=datetime.now(UTC), request=getattr(state, "registration_request", {}))
            if entity in (cert.HypermeshJob,cert.HypermeshLease): return uuid.uuid4() if state.live else None
            raise AssertionError(entity)
        async def scalars(self,stmt):
            return SimpleNamespace(all=lambda:list(state.runs.values()))
        def add(self,row): state.runs[row.id]=row
        async def commit(self):
            if state.fail_commit: raise SQLAlchemyError("PRIVATE_DB")
            state.commits+=1
        async def rollback(self):
            state.runs,selfvars,entryvars=self.before
            vars(state.device).clear();vars(state.device).update(selfvars)
            vars(state.entry).clear();vars(state.entry).update(entryvars)
    async def guc(session,tid): assert tid==state.tid
    async def auth(session,tid,digest,body,**kwargs):
        if tid!=state.tid or body.device_id!=state.device.id or body.request_id!=state.registration_id:
            raise HTTPException(401,"identity mismatch")
        if digest!=hashlib.sha256(("hm_dev_"+"s"*32).encode()).hexdigest(): raise HTTPException(401,"credential")
        if state.hold: state.device.owner_close_requested_at = datetime.now(UTC)
        return state.device,{"class_available":True,"path_a_state":getattr(state,"intake_state","accepted")}
    async def program(*args,**kwargs): return state.program
    async def owner(*args,**kwargs): return state.org
    monkeypatch.setattr(cert,"get_session_maker",lambda:Session)
    monkeypatch.setattr(cert,"set_current_tenant_id_guc",guc)
    monkeypatch.setattr(cert,"authenticated_snapshot",auth)
    monkeypatch.setattr(cert,"certification_program",program)
    monkeypatch.setattr(cert,"principal",lambda *args:(state.tid,{"sub":state.subject}))
    monkeypatch.setattr(cert,"owner",owner)
    monkeypatch.setattr(cert,"require_tenant_id",lambda request:uuid.UUID(request.headers["X-Tenant-ID"]))
    app=FastAPI();app.include_router(cert.router,prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://plane.test",
        headers={"X-Tenant-ID":str(state.tid),"Authorization":"Bearer hm_dev_"+"s"*32}) as client:
        yield client

BASE="/api/v1/hypermesh/agent/onboarding/certification"
def evidence(state):
    return {"host_image_hash":"sha256:"+"c"*64,"file_hash":state.program["file_hash"],
        "image_ref":state.entry.image_ref,"sample_ms":123,"tokens_per_second":10.0,
        "thermal_c":None,"context_tokens":4096,"prompt_tokens":4080,"generated_tokens":16,
        "context_elapsed_ms":100,"cleanup_complete":True,"tunnel_verified":True}

async def planned(client,state):
    result=await client.post(BASE+"/plan",json=state.body)
    assert result.status_code==200,result.text
    return {**state.body,"manifest_sha256":result.json()["manifest_sha256"]}


@pytest.mark.parametrize("image", [
    "foreign.test/runtime:test",
    "registry.test/runtime@sha256:" + "a" * 64,
])
async def test_new_certification_rejects_unapproved_or_pinned_runtime(client, state, image):
    state.entry.image_ref = image
    response = await client.post(BASE + "/plan", json=state.body)
    assert response.status_code == 409
    assert not state.runs


async def test_complete_flow_uses_durable_enrollment_and_stays_paused(client,state):
    body=await planned(client,state)
    run=state.runs[uuid.UUID(body["run_id"])]
    snapshot=copy.deepcopy(run.manifest)
    response=await client.post(BASE+"/result",json={**body,"evidence":evidence(state)})
    assert response.status_code==200 and response.json()["state"]=="passed"
    assert state.device.path_b_state=="green" and state.device.sell_state=="paused"
    response=await client.post(BASE+"/activation",json=body)
    assert response.status_code==200,response.text
    assert run.approved_at is None  # No second browser approval required.
    state.subject="another"
    approval={"run_id":body["run_id"],"manifest_sha256":body["manifest_sha256"]}
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-activation",json=approval)).status_code==403
    state.subject="owner"
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-activation",json=approval)).status_code==200
    response=await client.post(BASE+"/activation",json=body)
    assert response.status_code==200,response.text
    assert response.json()["activation_allowed"] and response.json()["selling_allowed"] is False
    assert state.device.sell_state=="paused" and run.manifest==snapshot
    state.entry.file_hash="sha256:"+"d"*64
    assert (await client.post(BASE+"/activation",json=body)).status_code==409

async def test_result_retry_is_idempotent_but_never_rewrites_evidence(client,state):
    body=await planned(client,state)
    e=evidence(state)
    for _ in range(2):
        response=await client.post(BASE+"/result",json={**body,"evidence":e})
        assert response.status_code==200 and response.json()["state"]=="passed"
    e["tokens_per_second"]=9.0
    assert (await client.post(BASE+"/result",json={**body,"evidence":e})).status_code==409

@pytest.mark.parametrize("field,value",[
    ("file_hash","sha256:"+"e"*64),("image_ref","other"),("context_tokens",8192),
    ("prompt_tokens",4079),("cleanup_complete",False),("tunnel_verified",False),
    ("tokens_per_second",0.1),
])
async def test_incomplete_or_out_of_band_evidence_cannot_certify(client,state,field,value):
    state.device.sell_state = "n/a"
    body=await planned(client,state);e=evidence(state);e[field]=value
    result=await client.post(BASE+"/result",json={**body,"evidence":e})
    assert result.status_code==200 and result.json()["state"]=="failed"
    assert state.device.path_b_state == "suspended"
    assert state.device.sell_state == "n/a"

async def test_commit_failure_does_not_acknowledge_certificate(client,state):
    body=await planned(client,state);state.fail_commit=True
    response=await client.post(BASE+"/result",json={**body,"evidence":evidence(state)})
    assert response.status_code==503 and "PRIVATE_DB" not in response.text
    assert state.device.path_b_state=="uncertified"
    state.fail_commit=False
    assert (await client.post(BASE+"/result",json={**body,"evidence":evidence(state)})).status_code==200

@pytest.mark.parametrize("kind",["hold","live","expired","hash","device","request","secret"])
async def test_changed_authority_blocks_result(client,state,kind):
    body=await planned(client,state);headers={}
    if kind=="hold":state.hold=True
    elif kind=="live":state.live=True
    elif kind=="expired":state.runs[uuid.UUID(body["run_id"])].expires_at=datetime.now(UTC)-timedelta(seconds=1)
    elif kind=="hash":body["manifest_sha256"]="f"*64
    elif kind=="device":body["device_id"]=str(uuid.uuid4())
    elif kind=="request":body["request_id"]=str(uuid.uuid4())
    elif kind=="secret":headers={"Authorization":"Bearer hm_dev_"+"x"*32}
    response=await client.post(BASE+"/result",json={**body,"evidence":evidence(state)},headers=headers)
    assert response.status_code in (401,409)
    assert state.device.path_b_state=="uncertified"

@pytest.mark.parametrize("source",["bartowski/model@main/model.gguf",
    "bartowski/model@"+"a"*40+"/../model.gguf","https://private.invalid/model","unknown/model@"+"a"*40+"/model.gguf"])
def test_model_source_requires_immutable_allowlisted_origin(source):
    assert not cert.source_ok(source)

async def test_program_contract_is_authenticated_and_has_no_fallback(state,monkeypatch):
    monkeypatch.delenv("AIUDITOR_REQUIRED_WRITER",raising=False)
    for kind in ("pass","no-envelope","wrong-hash","wrong-tenant","multi","redirect","unverified"):
        def handler(request):
            assert request.headers["X-Internal-Token"]=="PRIVATE_TOKEN"
            if request.url.path.endswith("/meta"):
                return httpx.Response(200,json={"role":"global","writer":"market"})
            if request.url.path.endswith("/suite"):
                rows=[{"id":str(uuid.uuid4()),"tenant_id":str(state.tid),"class_id":"agx-large","pack_id":"pack-v1","catalog_id":"model"}]
                if kind=="multi":rows.append({**rows[0],"id":str(uuid.uuid4()),"catalog_id":"another"})
                return httpx.Response(200,json=rows)
            row={"tenant_id":str(state.tid),"class_id":"agx-large","catalog_id":"model",
                "measurement_verified":True,"fit":True,"runtime":"nvidia","file_hash":state.program["file_hash"],
                "context":4096,"decode_tok_s":10.0,"thermal_c":None}
            if kind=="unverified": row["measurement_verified"] = False
            if kind=="wrong-hash":row["file_hash"]="bad"
            if kind=="wrong-tenant":row["tenant_id"]=str(uuid.uuid4())
            if kind=="redirect":return httpx.Response(302,headers={"Location":"https://evil.test"})
            return httpx.Response(200,json=[] if kind=="no-envelope" else [row])
        program=HttpProgramClient("http://aiuditor.test",internal_token="PRIVATE_TOKEN",transport=httpx.MockTransport(handler))
        if kind=="pass":
            assert await certification_program(program,tenant_id=state.tid,class_id="agx-large",nonce=state.body["nonce"])==state.program
        else:
            with pytest.raises(HTTPException):
                await certification_program(program,tenant_id=state.tid,class_id="agx-large",nonce=state.body["nonce"])

async def test_failed_inactive_run_can_retry_without_clearing_unrelated_suspension(client,state):
    body=await planned(client,state)
    bad={**evidence(state),"tokens_per_second":0.1}
    assert (await client.post(BASE+"/result",json={**body,"evidence":bad})).json()["state"]=="failed"
    assert state.device.path_b_state=="suspended"
    state.body["run_id"]=str(uuid.uuid4())
    fresh=await planned(client,state)
    assert state.device.path_b_state=="uncertified"
    assert (await client.post(BASE+"/result",json={**fresh,"evidence":evidence(state)})).json()["state"]=="passed"
    state.device.path_b_state="suspended"
    state.body["run_id"]=str(uuid.uuid4())
    assert (await client.post(BASE+"/plan",json=state.body)).status_code==409
    assert state.device.path_b_state=="suspended"

async def test_activation_permit_cannot_outlive_certification_run(client,state):
    body=await planned(client,state)
    assert (await client.post(BASE+"/result",json={**body,"evidence":evidence(state)})).status_code==200
    approval={"run_id":body["run_id"],"manifest_sha256":body["manifest_sha256"]}
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-activation",json=approval)).status_code==200
    run=state.runs[uuid.UUID(body["run_id"])]
    run.expires_at=datetime.now(UTC)+timedelta(seconds=20)
    response=await client.post(BASE+"/activation",json=body)
    assert response.status_code==200,response.text
    assert datetime.fromisoformat(response.json()["permit_expires_at"])==run.expires_at

async def test_maintenance_resume_renews_owner_authority_without_recertifying(client, state):
    body = await planned(client, state)
    assert (await client.post(BASE + "/result", json={**body, "evidence": evidence(state)})).status_code == 200
    run = state.runs[uuid.UUID(body["run_id"])]
    run.expires_at = datetime.now(UTC) - timedelta(days=7)
    approval = {"run_id": body["run_id"], "manifest_sha256": body["manifest_sha256"]}
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-activation", json=approval)).status_code == 409
    assert (await client.post(BASE + "/resume", json=body)).status_code == 409
    state.subject = "another"
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-resume", json=approval)).status_code == 403
    state.subject = "owner"
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-resume", json=approval)).status_code == 200
    response = await client.post(BASE + "/resume", json=body)
    assert response.status_code == 200, response.text
    assert response.json()["maintenance_resume"] is True
    assert response.json()["selling_allowed"] is False
    assert datetime.now(UTC) < datetime.fromisoformat(response.json()["permit_expires_at"]) <= datetime.now(UTC) + timedelta(minutes=2)
    assert state.device.sell_state == "paused"
    state.runs[uuid.UUID(body["run_id"])].approved_at = datetime.now(UTC) - timedelta(minutes=11)
    assert (await client.post(BASE + "/resume", json=body)).status_code == 409


@pytest.mark.parametrize("kind", ["hold", "lease", "superseded", "pins", "future-approval", "revoked-owner"])
async def test_resume_revalidates_current_authority(client, state, kind):
    body = await planned(client, state)
    assert (await client.post(BASE + "/result", json={**body, "evidence": evidence(state)})).status_code == 200
    approval = {"run_id": body["run_id"], "manifest_sha256": body["manifest_sha256"]}
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-resume", json=approval)).status_code == 200
    run = state.runs[uuid.UUID(body["run_id"])]
    if kind == "hold": state.hold = True
    elif kind == "lease": state.live = True
    elif kind == "superseded": state.device.path_b_state = "suspended"
    elif kind == "pins": state.entry.file_hash = "sha256:" + "e"*64
    elif kind == "future-approval": run.approved_at = datetime.now(UTC) + timedelta(minutes=1)
    elif kind == "revoked-owner": run.approved_by = "another"
    assert (await client.post(BASE + "/resume", json=body)).status_code in (403, 409)

async def test_newer_green_heartbeat_certification_does_not_strand_resume(client, state):
    body = await planned(client, state)
    assert (await client.post(BASE + "/result", json={**body, "evidence": evidence(state)})).status_code == 200
    state.device.last_path_b_at = datetime.now(UTC)
    approval = {"run_id": body["run_id"], "manifest_sha256": body["manifest_sha256"]}
    assert (await client.post("/api/v1/hypermesh/host-onboarding/approve-resume", json=approval)).status_code == 200
    assert (await client.post(BASE + "/resume", json=body)).status_code == 200


@pytest.mark.parametrize("operation", ["approve-activation", "approve-resume"])
@pytest.mark.parametrize("client_id,expected", [
    ("hypermesh-host-setup", 200), ("hypermesh-native", 200),
    ("controlplane-frontend", 403),
])
async def test_owner_approval_client_boundary(client, state, monkeypatch, operation, client_id, expected):
    from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt, mint_host_setup_session
    from hypermesh_service.host_registration import principal

    body = await planned(client, state)
    result = await client.post(BASE + "/result", json={**body, "evidence": evidence(state)})
    assert result.status_code == 200
    monkeypatch.setattr(cert, "principal", principal)
    mint = mint_host_setup_session if client_id == "hypermesh-host-setup" else mint_tenant_session_jwt
    token = mint(
        claims={"sub": state.owner, "azp": client_id, "email": "owner@example.com"},
        tenant_id=state.tid,
    )
    result = await client.post(
        "/api/v1/hypermesh/host-onboarding/" + operation,
        headers={"Authorization": "Bearer " + token},
        json={"run_id": body["run_id"], "manifest_sha256": body["manifest_sha256"]},
    )
    assert result.status_code == expected, result.text


@pytest.mark.parametrize("problem", ["revoked-registration", "owner-membership", "credential", "hold", "live-lease"])
async def test_durable_activation_rechecks_current_authority(client, state, monkeypatch, problem):
    body = await planned(client, state)
    assert (await client.post(BASE+"/result", json={**body, "evidence": evidence(state)})).status_code == 200
    if problem == "revoked-registration": state.registration_state = "denied"
    elif problem == "owner-membership":
        async def revoked(*args, **kwargs): raise HTTPException(403, "Owner no longer authorized")
        monkeypatch.setattr(cert, "owner", revoked)
    elif problem == "credential": client.headers["Authorization"] = "Bearer hm_dev_" + "x"*32
    elif problem == "hold": state.hold = True
    elif problem == "live-lease": state.live = True
    assert (await client.post(BASE+"/activation", json=body)).status_code in (401,403,409)


async def test_activation_uses_saved_owner_membership_without_browser_claims(client, state, monkeypatch):
    body = await planned(client, state)
    assert (await client.post(BASE+"/result", json={**body, "evidence": evidence(state)})).status_code == 200
    membership = {"id": str(uuid.uuid4()), "email": "owner@example.test"}
    state.registration_request = {"_owner_membership": membership}
    async def owner(session, tid, claims, *, expected_member_id=None):
        assert tid == state.tid
        assert claims == {"sub": state.owner, "email": membership["email"]}
        assert expected_member_id == membership["id"]
        return state.org
    monkeypatch.setattr(cert, "owner", owner)
    assert (await client.post(BASE+"/activation", json=body)).status_code == 200

async def test_existing_unverified_baseline_is_not_auto_creation(state):
    def handler(request):
        if request.url.path.endswith('/meta'):
            return httpx.Response(200, json={'role':'global','writer':'market'})
        if request.url.path.endswith('/suite'):
            return httpx.Response(200, json=[{'id':str(uuid.uuid4()), 'tenant_id':str(state.tid),
                'class_id':'agx-large','pack_id':'pack-v1','catalog_id':'model'}])
        return httpx.Response(200, json=[{'tenant_id':str(state.tid),'class_id':'agx-large',
            'catalog_id':'model','measurement_verified':False}])
    client = HttpProgramClient('http://aiuditor.test', internal_token='read', transport=httpx.MockTransport(handler))
    with pytest.raises(HTTPException) as error:
        await certification_program(client, tenant_id=state.tid, class_id='agx-large', nonce=state.body['nonce'], allow_missing=True)
    assert error.value.status_code == 409


@pytest.mark.parametrize(("changed", "accepted"), [
    ({}, True), ({"model_memory_bytes": 85}, True), ({"model_memory_bytes": 115}, True),
    ({"model_memory_bytes": 84}, False), ({"model_memory_bytes": 116}, False),
    ({"architecture": "amd64"}, False), ({"gpu": "another accelerator"}, False),
    ({"system_memory_bytes": 201}, False),
])
async def test_pending_intake_matches_reviewed_configuration(state, changed, accepted):
    import json
    from sqlalchemy import create_engine
    report = dict(profile="jetson", architecture="arm64", gpu="Orin", cpu="arm",
                  system_memory_bytes=200, model_memory_bytes=100)
    registration = SimpleNamespace(id=state.registration_id, request={
        "class_id": state.device.class_id, "hardware": {**report, **changed}})
    manifest = cert.frozen_manifest(state.entry, state.program, state.device)
    run = SimpleNamespace(id=uuid.uuid4(), manifest=manifest, evidence=evidence(state))
    reference, original, device = (uuid.uuid4() for _ in range(3))
    engine = create_engine("sqlite://")
    with engine.begin() as connection:
        connection.exec_driver_sql("create table hypermesh_host_registrations (id text, tenant_id text, device_id text, state text, request json)")
        connection.exec_driver_sql("create table hypermesh_onboarding_runs (id text, registration_id text, device_id text, tenant_id text, state text, approved_at datetime, approved_by text, manifest json)")
        connection.exec_driver_sql("insert into hypermesh_host_registrations values (?,?,?,'completed',?)",
            (original.hex, state.tid.hex, device.hex, json.dumps({"class_id":state.device.class_id,"hardware":report})))
        connection.exec_driver_sql("insert into hypermesh_onboarding_runs values (?,?,?,?,'passed',CURRENT_TIMESTAMP,'admin',?)",
            (reference.hex, original.hex, device.hex, state.tid.hex, json.dumps({**manifest,"purpose":"lab-qualification-v1"})))
        class Session:
            async def scalar(self, statement):
                return connection.scalar(statement)
        snapshot = {"path_a_state":"pending"}
        await cert.reconcile_known_intake(Session(), registration, state.device, snapshot, run)
        assert (snapshot["path_a_state"] == "accepted") is accepted
        if accepted:
            assert state.device.path_a["reference_run_id"] == str(reference)
        assert state.device.sell_state == "paused"


async def test_protocol_bound_host_cannot_use_onboarding_to_restore_certificate(client, state):
    body = await planned(client, state)
    state.device.path_b_state = 'green'
    state.device.last_path_b_at = datetime.now(UTC) - timedelta(days=2)
    state.device.observed_environment_hash = 'a' * 64
    state.device.certified_environment_hash = 'a' * 64
    state.device.required_certification_protocol = 'sustained-decode-v2'
    before = copy.deepcopy(vars(state.device))
    assert (await client.post(BASE+'/plan', json=state.body)).status_code == 409
    response = await client.post(BASE+'/result', json={**body, 'evidence': evidence(state)})
    assert response.status_code == 409
    assert vars(state.device) == before
    assert state.runs[uuid.UUID(body['run_id'])].state == 'planned'
