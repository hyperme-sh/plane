"""First measured baseline never acts as host certification or activation."""
import copy
import uuid

import httpx
import pytest
from fastapi import HTTPException

from test_onboarding_certification import state, client, evidence, BASE
from hypermesh_service import lab_qualification as lab
from hypermesh_service import onboarding_certification as cert
from hypermesh_service.program_client import HttpProgramClient

@pytest.fixture
async def lab_client(client, state, monkeypatch):
    monkeypatch.setattr(lab, "operator", lambda request: (state.tid, "program-operator"))
    app = client._transport.app
    app.include_router(lab.router, prefix="/api/v1")
    state.entry.certified = False
    state.entry.admission_id = None
    state.entry.origin = "lab"
    from hypermesh_service import certification_shape_registry as registry

    state.device.hardware_shape_signature = "sha256:" + "a"*64
    state.device.observed_environment_hash = "sha256:" + "e"*64
    state.shape_approved = True
    state.baseline_missing = False

    async def approved(_session, tid, signature):
        return tid == state.tid and signature == state.device.hardware_shape_signature and state.shape_approved

    async def program(*args, **kwargs):
        return {"missing_baseline": state.baseline_missing, "catalog_id": "model", "suite_id": "pack-v1"}

    monkeypatch.setattr(registry, "approved_in_session", approved)
    monkeypatch.setattr(lab, "certification_program", program)
    state.published = []
    state.publication_headers = []
    def writer(request):
        import json
        if request.method == "GET":
            return httpx.Response(200,json=[])
        state.published.append(json.loads(request.content)["envelope"])
        state.publication_headers.append(dict(request.headers))
        if request.headers.get("If-None-Match") == "*":
            assert request.url.path.endswith("/envelopes/initial")
        return httpx.Response(201, json={})
    app.state.program_client = HttpProgramClient("https://aiuditor.test", internal_token="internal-token", lab_report_key="test-lab-authority-"+"x"*40, transport=httpx.MockTransport(writer))
    return client

async def create(lab_client, state):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    run_id = uuid.UUID(state.body["run_id"])
    manifest = lab.qualification_manifest(state.entry, state.device, run_id, "pack-v1", "automatic-first-baseline")
    manifest["automatic"] = True
    run = cert.HypermeshOnboardingRun(
        id=run_id, tenant_id=state.tid, device_id=state.device.id, registration_id=state.registration_id,
        manifest=manifest, manifest_sha256=cert.sha(manifest), state="planned",
        created_at=now, expires_at=now+timedelta(hours=24),
    )
    state.runs[run_id] = run
    return {**state.body, "manifest_sha256": run.manifest_sha256}


async def report(lab_client, state, bound, failure=""):
    return await lab_client.post("/api/v1/hypermesh/agent/onboarding/qualification/result", json={
        **bound, "samples": [{**evidence(state), "measurement_id": mid} for mid in state.runs[uuid.UUID(bound["run_id"])].manifest["measurement_ids"]], "failure_code": failure,
        "software": {"kernel":"tegra-test", "os_version":"24.04", "installer_commit":"a"*40}})

async def test_first_reference_uses_only_shape_approval(lab_client, state):
    state.baseline_missing = True
    bound = await create(lab_client, state)
    run = state.runs[uuid.UUID(bound["run_id"])]
    before = copy.deepcopy(vars(state.device))
    result = await report(lab_client, state, bound)
    assert result.status_code == 200, result.text
    assert run.state == "passed" and run.approved_by == "plane:approved-hardware-shape"
    assert state.published[0]["decode_tok_s"] == 10
    assert state.publication_headers[-1]["if-none-match"] == "*"
    assert state.device.path_a["intake_result"] == "accepted"
    assert {k:v for k,v in vars(state.device).items() if k != "path_a"} == {k:v for k,v in before.items() if k != "path_a"}
    assert (await report(lab_client, state, bound)).status_code == 200
    assert len(state.published) == 1
    assert (await lab_client.post(BASE+"/result", json={**bound,"evidence":evidence(state)})).status_code == 409


@pytest.mark.parametrize("action", ["", "/publish", "/reject", "/retry"])
async def test_program_operator_has_no_per_run_mutation(lab_client, state, action):
    bound = await create(lab_client, state)
    root = "/api/v1/hypermesh/host-qualification/runs"
    url = root + (f"/{bound['run_id']}{action}" if action else "")
    response = await lab_client.post(url, json={})
    assert response.status_code in (404, 405)
    assert not state.published


@pytest.mark.parametrize("change", ["shape", "inventory", "catalog", "admission"])
async def test_publication_rechecks_shape_and_pins(lab_client, state, change):
    state.baseline_missing = True
    bound = await create(lab_client, state)
    if change == "shape":
        state.device.hardware_shape_signature = "sha256:" + "b"*64
    elif change == "inventory":
        state.device.observed_environment_hash = "sha256:" + "c"*64
    elif change == "catalog":
        state.entry.quant = "different"
    else:
        state.entry.admission_id = uuid.uuid4()
    assert (await report(lab_client, state, bound)).status_code == 409
    assert not state.published


async def test_existing_reference_is_not_replaced(lab_client, state):
    bound = await create(lab_client, state)
    response = await report(lab_client, state, bound)
    assert response.status_code == 200, response.text
    assert not state.published
    assert state.device.path_a["intake_result"] == "pending"


async def test_writer_refusal_keeps_same_reference_retryable(automatic, state, monkeypatch):
    from unittest.mock import AsyncMock

    writer = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(HttpProgramClient, "record_envelope", writer)
    bound = await create(automatic, state)
    assert (await report(automatic, state, bound)).status_code == 503
    run = state.runs[uuid.UUID(bound["run_id"])]
    assert run.state == "passed"
    assert state.device.path_a["intake_result"] == "pending"
    assert (await report(automatic, state, bound)).status_code == 200
    assert writer.await_args_list[0].kwargs == writer.await_args_list[1].kwargs


async def test_failed_evidence_retained_and_cannot_publish(lab_client,state):
    bound = await create(lab_client,state)
    response = await report(lab_client,state,bound,"workload")
    assert response.status_code == 200
    run = state.runs[uuid.UUID(bound["run_id"])]; assert run.state == "failed"
    review = {"manifest_sha256":run.manifest_sha256,"evidence_sha256":cert.sha(run.evidence)}
    assert (await lab_client.post(f'/api/v1/hypermesh/host-qualification/runs/{run.id}/publish',json=review)).status_code == 404
    assert not state.published
    assert (await report(lab_client,state,bound)).status_code == 409

async def test_lab_identity_and_workload_guards(lab_client,state):
    await create(lab_client,state)
    bad = {**state.body,"device_id":str(uuid.uuid4())}
    assert (await lab_client.post("/api/v1/hypermesh/agent/onboarding/qualification/plan",json=bad)).status_code == 401
    state.live = True
    assert (await lab_client.post("/api/v1/hypermesh/agent/onboarding/qualification/plan",json=state.body)).status_code == 409

async def test_pending_qualification_is_device_authenticated_and_checks_idle(lab_client, state):
    url = "/api/v1/hypermesh/agent/onboarding/qualification/pending"
    body = {key: value for key, value in state.body.items() if key != "run_id"}
    response = await lab_client.post(url, json=body)
    assert response.status_code == 200, response.text
    assert response.json() == {"run": None}
    foreign = await lab_client.post(url, json={**body, "device_id": str(uuid.uuid4())})
    assert foreign.status_code == 401
    state.live = True
    busy = await lab_client.post(url, json=body)
    assert busy.status_code == 409


async def test_claim_replay_excludes_another_agent_and_manual_result(lab_client, state):
    bound = await create(lab_client, state)
    url = "/api/v1/hypermesh/agent/onboarding/qualification/claim"
    claimed = {**bound, "claim_id": str(uuid.uuid4())}
    first = await lab_client.post(url, json=claimed)
    assert first.status_code == 200, first.text
    replay = await lab_client.post(url, json=claimed)
    assert replay.status_code == 200, replay.text
    other = await lab_client.post(url, json={**claimed, "claim_id": str(uuid.uuid4())})
    assert other.status_code == 409
    assert (await report(lab_client, state, bound)).status_code == 409
    assert (await report(lab_client, state, claimed)).status_code == 200
    assert (await report(lab_client, state, claimed)).status_code == 200


@pytest.mark.parametrize("problem",["cleanup","pin","context","tunnel","missing","duplicate","foreign"])
def test_baseline_requires_three_bound_complete_samples(problem):
    manifest={"file_hash":"sha256:"+"a"*64,"image_digest":"registry.test/runtime:test","context_tokens":512,"measurement_ids":[str(i)*64 for i in range(3)]}
    sample=lab.Sample(measurement_id="0"*64,host_image_hash="sha256:"+"c"*64,file_hash=manifest["file_hash"],image_ref=manifest["image_digest"],sample_ms=500,tokens_per_second=12,context_tokens=512,prompt_tokens=496,generated_tokens=16,context_elapsed_ms=50,cleanup_complete=True,tunnel_verified=True)
    samples=[sample.model_copy(update={"measurement_id":str(i)*64}) for i in range(3)]
    if problem=="cleanup":samples[0].cleanup_complete=False
    if problem=="pin":samples[0].file_hash="sha256:"+"f"*64
    if problem=="context":samples[0].context_tokens=4096
    if problem=="tunnel":samples[0].tunnel_verified=False
    if problem=="missing":samples.pop()
    if problem=="duplicate":samples[1]=samples[0]
    if problem=="foreign":samples[0].measurement_id="f"*64
    assert lab.summary(manifest,samples,"") is None


@pytest.mark.parametrize("token",[None,"hm_dev_"+"s"*32,"arbitrary"])
def test_operator_rejects_untrusted_credentials(token):
    from starlette.requests import Request
    headers=[] if token is None else [(b"authorization",("Bearer "+token).encode())]
    with pytest.raises(HTTPException):
        lab.operator(Request({"type":"http","headers":headers}))

@pytest.mark.parametrize("status",[302,403,503])
async def test_writer_requires_success_response(status):
    writer=HttpProgramClient("https://aiuditor.test",internal_token="test",transport=httpx.MockTransport(lambda request:httpx.Response(status)))
    assert not await writer.record_envelope(tenant_id=uuid.uuid4(),class_id="agx-large",catalog_id="model",file_hash="sha256:"+"a"*64,runtime="nvidia")


@pytest.fixture
async def automatic(lab_client,state,monkeypatch):
    state.baseline_missing=True
    async def program(*args,**kwargs):
        assert kwargs["allow_missing"] is True
        if state.baseline_missing is None:raise HTTPException(409,"AIuditor unavailable")
        return {"missing_baseline":state.baseline_missing,"catalog_id":"model","suite_id":"pack-v1",
                "baseline_source":getattr(state,"baseline_source",None)}
    monkeypatch.setattr(lab,"certification_program",program)
    return lab_client

async def test_missing_baseline_promotes_once_and_publishes_automatically(automatic,state):
    url="/api/v1/hypermesh/agent/onboarding/qualification/next"
    first=await automatic.post(url,json=state.body)
    assert first.status_code==200,first.text
    decision=first.json();assert decision["action"]=="qualification"
    run=state.runs[uuid.UUID(decision["run_id"])]; assert run.manifest["automatic"]
    assert (await automatic.post(url,json=state.body)).json()["run_id"]==decision["run_id"]
    assert len(state.runs)==1
    bound={**state.body,"run_id":decision["run_id"],"manifest_sha256":run.manifest_sha256}
    assert (await report(automatic,state,bound)).status_code==200
    assert state.runs[run.id].approved_by == "plane:approved-hardware-shape"
    assert state.publication_headers[-1]["if-none-match"] == "*"
    state.baseline_missing=False
    assert (await automatic.post(url,json=state.body)).json()["action"]=="certification"
    assert state.device.path_b_state=="uncertified" and state.device.sell_state=="paused"


@pytest.mark.parametrize("missing",[False,None])
async def test_existing_or_unavailable_baseline_never_creates_lab_run(automatic,state,missing):
    state.baseline_missing=missing
    result=await automatic.post("/api/v1/hypermesh/agent/onboarding/qualification/next",json=state.body)
    assert result.status_code==(200 if missing is False else 409)
    assert not state.runs


@pytest.mark.parametrize("failure", ["preflight", "acquisition", "workload", "tunnel", "interrupted"])
async def test_failed_auto_run_retries_on_host_request(automatic,state,failure):
    url="/api/v1/hypermesh/agent/onboarding/qualification/next"
    first=(await automatic.post(url,json=state.body)).json()
    run=state.runs[uuid.UUID(first["run_id"])]
    await report(automatic,state,{**state.body,"run_id":first["run_id"],"manifest_sha256":run.manifest_sha256},failure)
    original=copy.deepcopy(run.evidence)
    response=await automatic.post(url,json=state.body)
    assert response.status_code==200,response.text
    assert response.json()["run_id"]!=first["run_id"]
    assert len(state.runs)==2 and run.evidence==original
    nxt=(await automatic.post(url,json=state.body)).json()
    assert nxt["action"]=="qualification" and nxt["run_id"]==response.json()["run_id"]


async def test_expired_host_attempt_is_replaced_once(automatic, state):
    from datetime import datetime, UTC, timedelta
    url="/api/v1/hypermesh/agent/onboarding/qualification/next"
    first=(await automatic.post(url,json=state.body)).json()
    old=state.runs[uuid.UUID(first["run_id"])]
    old.expires_at=datetime.now(UTC)-timedelta(seconds=1)
    fresh=(await automatic.post(url,json=state.body)).json()
    assert fresh["action"]=="qualification" and fresh["run_id"]!=first["run_id"]
    assert state.runs[uuid.UUID(fresh["run_id"])].manifest["retry_of"]==first["run_id"]
    assert (await automatic.post(url,json=state.body)).json()["run_id"]==fresh["run_id"]
    assert len(state.runs)==2


@pytest.mark.parametrize("gate", ["hold", "live", "credential"])
async def test_failed_run_retry_preserves_host_authorization_gates(automatic,state,gate):
    url="/api/v1/hypermesh/agent/onboarding/qualification/next"
    first=(await automatic.post(url,json=state.body)).json()
    old=state.runs[uuid.UUID(first["run_id"])];old.state="failed"
    if gate=="credential":
        automatic.headers["Authorization"]="Bearer hm_dev_"+"x"*32
    else:
        setattr(state,gate,True)
    result=await automatic.post(url,json=state.body)
    assert result.status_code in (401,409)
    assert len(state.runs)==1


def test_failure_summary_is_per_node_and_tenant_before_pagination():
    from datetime import UTC, datetime, timedelta
    from sqlalchemy import create_engine, text
    # Execute the ranking query against rows whose UUID order differs from time.
    # No evidence is deleted; non-failure rows remain outside this filter.
    engine = create_engine("sqlite://")
    tenant, other, node, second = (uuid.uuid4() for _ in range(4))
    old, latest, foreign, second_failure, passed = [uuid.UUID(int=i) for i in (99,2,100,3,101)]
    now = datetime.now(UTC)
    with engine.begin() as connection:
        connection.execute(text("CREATE TABLE hypermesh_onboarding_runs (id TEXT, tenant_id TEXT, device_id TEXT, state TEXT, created_at DATETIME, manifest JSON)"))
        for run_id, tid, device, state, age in (
            (old,tenant,node,"failed",2), (latest,tenant,node,"failed",1),
            (foreign,other,node,"failed",0), (second_failure,tenant,second,"failed",0),
            (passed,tenant,node,"passed",0),
        ):
            connection.execute(text("INSERT INTO hypermesh_onboarding_runs VALUES (:id,:tenant,:device,:state,:created,:manifest)"),
                dict(id=run_id.hex, tenant=tid.hex, device=device.hex, state=state,
                     created=now-timedelta(hours=age), manifest='{"purpose":"lab-qualification-v1"}'))
        assert set(connection.scalars(lab.latest_failure_ids(tenant))) == {latest,second_failure}
        assert connection.scalar(text("SELECT count(*) FROM hypermesh_onboarding_runs")) == 5


async def test_existing_benchmark_approval_reconciles_intake_without_another_click(lab_client, state):
    bound = await create(lab_client, state)
    assert (await report(lab_client,state,bound)).status_code == 200
    run = state.runs[uuid.UUID(bound["run_id"])]
    from datetime import UTC, datetime
    run.approved_by, run.approved_at = "original-reviewer", datetime.now(UTC)
    snapshot = {"path_a_state":"pending"}
    # Mirror an approval published by a release before intake was wired in.
    async with cert.transaction(state.tid) as session:
        await cert.reconcile_reviewed_intake(session,state.tid,state.device,snapshot,state.registration_id)
    assert snapshot["path_a_state"] == "accepted"
    assert state.device.path_a["reviewed_by"] == "original-reviewer"
    assert state.device.sell_state == "paused"


@pytest.mark.parametrize("kind", ["rejected", "retired", "different-installation", "different-class", "failed"])
async def test_benchmark_approval_cannot_override_unrelated_intake_state(lab_client,state,kind):
    bound = await create(lab_client,state)
    assert (await report(lab_client,state,bound)).status_code == 200
    run = state.runs[uuid.UUID(bound["run_id"])]
    from datetime import UTC, datetime
    run.approved_by,run.approved_at = "reviewer",datetime.now(UTC)
    if kind == "rejected": state.device.path_a["intake_result"] = "rejected"
    elif kind == "retired": state.device.enrolled = False
    elif kind == "different-installation": state.device.path_a["identity"] = str(uuid.uuid4())
    elif kind == "different-class": state.device.class_id = "different"
    else: run.state = "failed"
    before = copy.deepcopy(state.device.path_a)
    with pytest.raises(HTTPException): lab.accept_reviewed_intake(state.device,run)
    assert state.device.path_a == before


async def test_activation_finishes_existing_approved_host_without_new_admin_action(lab_client,state):
    from datetime import UTC, datetime
    from test_onboarding_certification import planned
    bound = await create(lab_client,state)
    assert (await report(lab_client,state,bound)).status_code == 200
    qualification = state.runs[uuid.UUID(bound["run_id"])]
    qualification.approved_by, qualification.approved_at = "already-approved", datetime.now(UTC)
    state.intake_state = "pending"
    state.body["run_id"] = str(uuid.uuid4())
    certification = await planned(lab_client,state)
    assert (await lab_client.post(BASE+"/result",json={**certification,"evidence":evidence(state)})).status_code == 200
    response = await lab_client.post(BASE+"/activation",json=certification)
    assert response.status_code == 200,response.text
    assert state.device.path_a["intake_result"] == "accepted"
    assert state.device.path_a["reviewed_by"] == "already-approved"
    assert state.device.sell_state == "paused"
    assert not state.published  # No second publication or approval request.


@pytest.mark.parametrize("purpose",["service","ir"])
@pytest.mark.parametrize("scopes",[[],["operator:program"]])
def test_generic_exchanges_cannot_authorize_qualification_or_review(purpose,scopes):
    from controlplane_identity.security.api_key_exchange_jwt import mint_api_key_session_jwt
    from starlette.requests import Request
    tenant=uuid.uuid4()
    token=mint_api_key_session_jwt(key_record_id=uuid.uuid4(),tenant_id=tenant,purpose=purpose,scopes=scopes)
    request=Request({"type":"http","headers":[(b'authorization',('Bearer '+token).encode()),(b'x-tenant-id',str(tenant).encode())]})
    with pytest.raises(HTTPException) as denied:lab.operator(request)
    assert denied.value.status_code==403


async def test_drift_retires_claimed_assignment_before_replacing_it(automatic, state):
    from datetime import UTC, datetime

    url = "/api/v1/hypermesh/agent/onboarding/qualification/next"
    previous = (await automatic.post(url, json=state.body)).json()
    old = state.runs[uuid.UUID(previous["run_id"])]
    old.agent_claim_id = uuid.uuid4()
    state.device.observed_environment_hash = "sha256:" + "f"*64
    response = await automatic.post(url, json=state.body)
    assert response.status_code == 200, response.text
    assert response.json()["run_id"] != previous["run_id"]
    assert old.state == "cancelled" and old.completed_at <= datetime.now(UTC)
    assert old.agent_claim_id is not None
