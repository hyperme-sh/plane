from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import uuid

import pytest
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.certification_admin import host_status


@pytest.fixture
def device():
    now = datetime.now(UTC)
    return SimpleNamespace(id=uuid.uuid4(), host_name="lab-host", class_id="agx-large",
        last_heartbeat_at=now, last_path_b_at=now-timedelta(hours=1),
        observed_environment_hash="sha256:observed", certified_environment_hash="sha256:observed",
        path_b_state="green", loaded_instance_state="none", loaded_catalog_id=None, sell_state="paused", lab=False, path_a={"intake_result":"accepted"}, role="host", host_type="model")


def test_host_build_requires_the_current_fresh_heartbeat(device):
    now = device.last_heartbeat_at
    health = SimpleNamespace(received_at=now, build_commit="a" * 40,
                             build_number=42, build_version="0.1.0", build_channel="test")
    assert host_status(device, now=now, health=health)["host_build"] == {
        "commit": "a" * 40, "number": 42, "version": "0.1.0", "channel": "test"}
    assert host_status(device, now=now + timedelta(minutes=3), health=health)["host_build"] is None
    health.received_at = now - timedelta(seconds=1)
    assert host_status(device, now=now, health=health)["host_build"] is None


def test_approval_does_not_become_host_certificate(device):
    device.path_b_state="uncertified";device.last_path_b_at=None
    benchmark=SimpleNamespace(id=uuid.uuid4(),state="passed",approved_at=datetime.now(UTC),
        manifest={"catalog_id":"model"},completed_at=datetime.now(UTC),expires_at=datetime.now(UTC)+timedelta(hours=1))
    result=host_status(device,benchmark)
    assert result["benchmark"]["decision"]=="approved"
    assert not result["certificate_current"]
    assert result["certification_state"]=="uncertified"
    assert "accepted compact measurement" in " ".join(result["blockers"])


@pytest.mark.parametrize("problem",["drift","future","suspended","missing"])
def test_certificate_requires_current_inventory_bound_acceptance(device,problem):
    if problem=="drift":device.certified_environment_hash="sha256:old"
    elif problem=="future":device.last_path_b_at=datetime.now(UTC)+timedelta(hours=1)
    elif problem=="suspended":device.path_b_state="suspended"
    else:device.observed_environment_hash=None
    assert not host_status(device)["certificate_current"]


def test_old_certificate_stays_current_with_matching_inventory(device):
    device.last_path_b_at -= timedelta(days=30)
    row = host_status(device)
    assert row["certificate_current"]
    assert row["certificate_expires_at"] is None


def test_current_host_and_native_gap_are_distinct(device):
    assert host_status(device)["certificate_current"]
    device.class_id="darwin-arm64-lab";device.path_b_state="uncertified"
    row=host_status(device)
    assert not row["request_supported"] and not row["certificate_current"]
    assert "Native Mac certificates use the host CLI" in " ".join(row["blockers"])


@pytest.mark.parametrize("problem",["stale","loaded","hold","selling","pending"])
def test_request_controls_preserve_workloads(device,problem):
    job=None
    if problem=="stale":device.last_heartbeat_at=datetime.now(UTC)-timedelta(minutes=3)
    elif problem=="loaded":device.loaded_instance_state="green"
    elif problem=="hold":device.owner_close_requested_at = datetime.now(UTC)
    elif problem=="selling":device.sell_state="selling"
    else:job=SimpleNamespace(id=uuid.uuid4(),status="pending",created_at=datetime.now(UTC),
        completed_at=None,dispatch_skip_reason="waiting for idle",result_effects_completed_at=None)
    row = host_status(device,job=job)
    assert not row["request_supported"]
    assert row["measurement_supported"]


def test_status_never_serializes_credentials(device):
    device.device_secret_hash="PRIVATE";device.wg_public_key="PRIVATE"
    assert "PRIVATE" not in str(host_status(device))


def test_suspended_check_time_is_not_mislabeled_certificate_acceptance(device):
    device.path_b_state="suspended"
    row=host_status(device)
    assert row["certified_at"] is None and row["certificate_expires_at"] is None


def test_pending_older_work_and_live_lease_disable_request(device):
    assert not host_status(device,pending_work=True)["request_supported"]
    assert not host_status(device,live_lease=True)["request_supported"]


def test_latest_record_query_scopes_tenant_and_page_before_ranking():
    from sqlalchemy import create_engine, text
    from hypermesh_service.certification_admin import latest_ids
    from hypermesh_service.models import HypermeshOnboardingRun
    engine=create_engine("sqlite://")
    tenant,other,node,outside=(uuid.uuid4()for _ in range(4))
    now=datetime.now(UTC)
    with engine.begin() as c:
        c.execute(text("CREATE TABLE hypermesh_onboarding_runs (id TEXT, tenant_id TEXT, device_id TEXT, created_at DATETIME, manifest JSON)"))
        for identity,tid,device,age in ((99,tenant,node,2),(2,tenant,node,1),(100,other,node,0),(3,tenant,outside,0)):
            c.execute(text("INSERT INTO hypermesh_onboarding_runs VALUES (:id,:tenant,:device,:created,:manifest)"),dict(
                id=uuid.UUID(int=identity).hex,tenant=tid.hex,device=device.hex,
                created=now-timedelta(hours=age),manifest='{"purpose":"lab-qualification-v1"}'))
        result=c.scalars(latest_ids(HypermeshOnboardingRun,tenant,[node],
            HypermeshOnboardingRun.manifest["purpose"].as_string()=="lab-qualification-v1")).all()
        assert result==[uuid.UUID(int=2)]
        assert c.scalar(text("SELECT count(*) FROM hypermesh_onboarding_runs"))==4


@pytest.mark.parametrize("permissions",[[],["admin"],["operator:console"],["operator:support"]])
async def test_inventory_endpoint_requires_program_operator(permissions):
    import httpx
    from fastapi import FastAPI
    from conftest import tenant_session_headers
    from hypermesh_service.certification_admin import router
    app=FastAPI();app.include_router(router,prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url="https://plane.test")as client:
        r=await client.get('/api/v1/hypermesh/host-qualification/hosts',headers=tenant_session_headers(uuid.uuid4(),permissions=permissions))
    assert r.status_code==403


async def test_live_listing_is_paged_bounded_and_read_only(device, monkeypatch):
    import copy
    from contextlib import asynccontextmanager
    import httpx
    from fastapi import FastAPI
    from hypermesh_service import certification_admin as admin
    tenant=uuid.uuid4()
    devices=[copy.deepcopy(device) for _ in range(3)]
    for i,row in enumerate(devices):row.id=uuid.UUID(int=i+1)
    calls=[]
    class Session:
        async def execute(self, stmt):
            assert tenant in stmt.compile().params.values()
            return SimpleNamespace(one=lambda: (8, 1, 1, 1, 1, 1, 6, 2))
        async def scalars(self,stmt):
            calls.append(stmt)
            assert tenant in stmt.compile().params.values()
            if len(calls)==1:
                assert stmt.compile().params['_param_1' if '_param_1' in stmt.compile().params else 'param_1']==3
                return SimpleNamespace(all=lambda:devices)
            if len(calls) == 5:
                return SimpleNamespace(all=lambda: [
                    SimpleNamespace(device_id=devices[0].id, status="failed",
                                    dispatch_skip_reason="unbenchable:runtime_rejected"),
                    SimpleNamespace(device_id=devices[1].id, status="passed", dispatch_skip_reason=None),
                ])
            # Only the current page's IDs may enter dependent queries.
            for value in stmt.compile().params.values():
                if isinstance(value,list) and value and all(isinstance(v,uuid.UUID) for v in value):
                    assert devices[2].id not in value
            return SimpleNamespace(all=lambda:[])
    @asynccontextmanager
    async def transaction(tid):
        assert tid==tenant
        yield Session()
    monkeypatch.setattr(admin,"operator",lambda request:(tenant,"operator"))
    monkeypatch.setattr(admin.cert,"transaction",transaction)
    app=FastAPI();app.include_router(admin.router,prefix='/api/v1')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='https://plane.test')as client:
        response=await client.get('/api/v1/hypermesh/host-qualification/hosts?limit=2')
    assert response.status_code==200,response.text
    body=response.json()
    assert len(body['hosts'])==2 and body['next_cursor']==str(devices[1].id)
    assert body["hosts"][0]["certification_state"] == "unbenchable"
    assert body["hosts"][0]["unbenchable_reason"] == "runtime_rejected"
    assert body["hosts"][1]["certification_state"] != "unbenchable"
    assert body['measurement_models']==[] and len(calls)==11
    assert body['fleet_counts'] == {'selling': 2, 'offline': 2, 'paused': 1, 'off': 1, 'draining': 1, 'n/a': 1, 'unbenchable': 1}
    assert response.headers['cache-control']=='no-store'


def test_an_active_benchmark_plan_is_not_idle_for_other_work(device):
    plan=SimpleNamespace(id=uuid.uuid4(),state="planned",expires_at=datetime.now(UTC)+timedelta(hours=1),
        approved_at=None,manifest={"catalog_id":"model"},completed_at=None)
    row=host_status(device,plan)
    assert not row["request_supported"] and not row["measurement_supported"]
    assert "authorized host measurement" in " ".join(row["blockers"])


def test_an_older_or_non_qualification_onboarding_plan_still_reserves_host(device):
    row=host_status(device,planned_work=True)
    assert not row["request_supported"] and not row["measurement_supported"]



def test_suspended_and_other_reservations_are_scoped_before_readiness():
    from sqlalchemy import create_engine, text
    from hypermesh_service.certification_admin import reserved_device_ids
    engine=create_engine("sqlite://")
    tenant,other,node,finished,foreign,outside=(uuid.uuid4()for _ in range(6))
    with engine.begin()as c:
        c.execute(text("CREATE TABLE hypermesh_leases (tenant_id TEXT, device_id TEXT, status TEXT)"))
        for tid,device,status in ((tenant,node,"suspended"),(tenant,finished,"ended"),(other,foreign,"active"),(tenant,outside,"active")):
            c.execute(text("INSERT INTO hypermesh_leases VALUES (:tenant,:device,:status)"),dict(tenant=tid.hex,device=device.hex,status=status))
        assert c.scalars(reserved_device_ids(tenant,[node,finished,foreign])).all()==[node]


def test_active_plan_lookup_does_not_hide_older_work_behind_a_new_receipt():
    from sqlalchemy import create_engine,text
    from hypermesh_service.certification_admin import latest_ids
    from hypermesh_service.models import HypermeshOnboardingRun as Run
    engine=create_engine("sqlite://")
    tenant,other,node=(uuid.uuid4()for _ in range(3));now=datetime.now(UTC)
    with engine.begin()as c:
        c.execute(text("CREATE TABLE hypermesh_onboarding_runs (id TEXT,tenant_id TEXT,device_id TEXT,created_at DATETIME,expires_at DATETIME,state TEXT,manifest JSON)"))
        for identity,tid,state,age,ttl in ((99,tenant,"planned",3,1),(2,tenant,"passed",1,1),(3,tenant,"planned",0,-1),(4,other,"planned",0,1)):
            c.execute(text("INSERT INTO hypermesh_onboarding_runs VALUES (:id,:tenant,:device,:created,:expires,:state,:manifest)"),dict(
                id=uuid.UUID(int=identity).hex,tenant=tid.hex,device=node.hex,created=now-timedelta(hours=age),expires=now+timedelta(hours=ttl),state=state,manifest='{}'))
        assert c.scalars(latest_ids(Run,tenant,[node],Run.state=="planned",Run.expires_at>now)).all()==[uuid.UUID(int=99)]


@pytest.mark.parametrize("problem",["lab","class-unavailable","registration-missing","supervisor"])
def test_reference_measurement_readiness_matches_the_existing_inactive_host_action(device,problem):
    kwargs={}
    if problem=="lab":device.lab=True
    elif problem=="class-unavailable":kwargs['class_available']=False
    elif problem=="registration-missing":kwargs['registration_complete']=False
    else:device.host_type="supervisor"
    row=host_status(device,**kwargs)
    assert not row['measurement_supported'] and row['measurement_blockers']


@pytest.mark.parametrize("class_id", [
    "darwin-arm64-lab", "amd-halo-vulkan-lab", "amd-ryzen-ai-max-395", "amd-ryzen-ai-max-495",
])
def test_native_certificate_is_visible_without_remote_window_eligibility(device, class_id):
    device.class_id = class_id
    report=host_status(device)
    assert report['certificate_current'] and report['certified_at']==device.last_path_b_at
    assert not report['request_supported'] and not report['measurement_supported']
    assert 'no control-plane certificate evaluator' not in ' '.join(report['blockers'])
    device.certified_environment_hash='sha256:old'
    assert not host_status(device)['certificate_current']


def test_series_calibration_is_bounded_to_current_job_and_environment(device):
    device.hardware_shape_signature = "sha256:" + "a" * 64
    now = device.last_heartbeat_at
    image = SEEDED_LLAMA_RUNTIME
    digest = "sha256:" + "c" * 64
    environment = device.observed_environment_hash
    job_id = uuid.uuid4()
    result = dict(measurement_protocol="sustained-decode-v3", job_id=str(job_id), device_id=str(device.id),
        environment_hash=environment, file_hash=digest, measurement={
            "image_digest": image, "context_prompt_tokens": 496, "context_generated_tokens": 16,
            "context_elapsed_ms": 2000,
            "warmup": {"decode_tokens": 64, "decode_elapsed_ms": 1000},
            "samples": [{"decode_tokens": 64, "decode_elapsed_ms": n} for n in (2000, 4000, 8000)],
        })
    summary = dict(sample_count=3, median_tok_s=16.0, spread_tok_s=24.0, units="tokens_per_second")
    job = SimpleNamespace(id=job_id, device_id=device.id, suite_id="sustained-decode-v3",
        kind="compact_cert", catalog_id="core", status="failed", created_at=now,
        completed_at=now, dispatch_skip_reason="Certification rejected: unstable decode samples",
        result_effects_completed_at=now, environment_hash=environment,
        lab_binding=dict(hardware_shape_signature=device.hardware_shape_signature, catalog_id="core",
                         environment_hash=environment, image_digest=image, file_hash=digest,
                         context_tokens=512, source_ref="PRIVATE"),
        certification_evidence=dict(result=result, measurement_summary=summary))
    data = host_status(device, job=job)["latest_job"]["series_calibration"]
    assert data["runtime_image"] == image
    assert data["measurement_summary"] == summary
    assert data["assigned_limits"] is None
    job.certification_policy = {"revision": "v3-default-v1", "source": "default",
        "decode_lower_tolerance": 0.12, "max_relative_spread": 0.20, "thermal_slack_c": 15.0}
    assert host_status(device, job=job)["latest_job"]["series_calibration"]["assigned_limits"] == job.certification_policy
    assert data["current_limits"] == {
        "decode_lower_tolerance": 0.10,
        "max_relative_spread": 0.20,
        "thermal_slack_c": 15.0,
    }
    assert data["class_reference"] is None
    assert "PRIVATE" not in str(data) and "warmup" not in str(data)
    reference = dict(revision="d" * 64, decode_tok_s=17.0)
    job.certification_evidence["class_reference"] = reference
    assert host_status(device, job=job)["latest_job"]["series_calibration"]["class_reference"] == reference
    device.environment_changed_at = now + timedelta(seconds=1)
    assert host_status(device, job=job)["latest_job"]["series_calibration"] is None
    device.environment_changed_at = None
    device.observed_environment_hash = "sha256:other"
    assert host_status(device, job=job)["latest_job"]["series_calibration"] is None


def test_tolerance_changes_reject_unknown_metrics_and_unsafe_numbers():
    from pydantic import ValidationError

    from hypermesh_service.threshold_policy_admin import PolicyChange, Tolerances, public_policy

    limits = {"decode_lower_tolerance": 0.1, "max_relative_spread": 0.2, "thermal_slack_c": 15}
    defaults = {"revision": "default-v1", "source": "default", **limits}
    for bad in ({"decode_lower_tolerance": 1}, {"thermal_slack_c": float("nan")},
                {"cpu_speed": 12}, {"max_relative_spread": -1}):
        with pytest.raises(ValidationError):
            Tolerances.model_validate({**limits, **bad})
    change = PolicyChange.model_validate({"expected_revision": "default-v1", "reason": "Documented exception", "tolerances": limits})
    assert change.tolerances.model_dump(exclude_none=True) == limits
    override = {"revision": "override", "source": "network", "changed_by": "operator", **limits}
    assert "changed_by" not in public_policy(defaults, override)["policy"]
    partial = public_policy(defaults, {"revision": "partial", "source": "network",
                                       "decode_lower_tolerance": 0.15, "reason": "Reviewed exception"})
    assert partial["policy"] == {**defaults, "revision": "partial", "source": "network",
                                 "decode_lower_tolerance": 0.15}
    assert partial["overridden_metrics"] == ["decode_lower_tolerance"]
    assert partial["reason"] == "Reviewed exception"
    assert public_policy(defaults, {"revision": "clear", "source": "network_clear"}) == {
        "edit_revision": "clear", "policy": defaults, "defaults": defaults,
        "overridden_metrics": [], "reason": None,
    }


async def test_tolerance_write_authority_and_exact_network_scope(monkeypatch):
    import json
    from contextlib import asynccontextmanager

    import httpx
    from fastapi import FastAPI, HTTPException

    from hypermesh_service import threshold_policy_admin as admin
    from hypermesh_service.sustained_certification import current_series_policy

    tenant, other = uuid.uuid4(), uuid.uuid4()
    key = "a" * 64
    shape = "sha256:" + "b" * 64
    policies = {}
    revoked = True
    defaults = current_series_policy()

    class Session:
        def __init__(self, scope):
            self.scope = scope

        async def execute(self, stmt, values):
            sql = str(stmt)
            if "advisory_xact_lock" in sql:
                assert str(self.scope) in values["lock_key"]
                return None
            assert values["tenant"] == self.scope and values["key"] == key
            if sql.lstrip().startswith("INSERT"):
                policies[self.scope] = json.loads(values["limits"])
                return None
            row = SimpleNamespace(profile={"hardware_shape_signature": shape}, limits=defaults)
            return SimpleNamespace(one_or_none=lambda: row if self.scope == tenant else None)

        async def scalar(self, stmt, values):
            assert values["tenant"] == self.scope
            if "FROM hypermesh_certification_shapes" in str(stmt):
                return self.scope == tenant and values["signature"] == shape
            return policies.get(self.scope)

    @asynccontextmanager
    async def transaction(scope):
        yield Session(scope)

    app = FastAPI()
    app.include_router(admin.router)
    monkeypatch.setattr(admin.cert, "transaction", transaction)
    async def current_authority(request, scope, subject, *, network):
        assert scope in {tenant, other}
        assert subject == "operator"
        if revoked:
            raise HTTPException(403, "Network authority revoked")

    monkeypatch.setattr(admin, "require_current_network_operator", current_authority)
    path = f"/hypermesh/host-qualification/profiles/{key}/tolerances"
    edit = {"expected_revision": defaults["revision"], "reason": "Synthetic test",
            "tolerances": {"decode_lower_tolerance": 0.15}}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                base_url="https://plane.test") as client:
        assert (await client.put(path, json=edit)).status_code == 403
        monkeypatch.setattr(admin, "network_admin",
                            lambda request: (uuid.UUID(request.headers["X-Tenant-ID"]), "operator"))
        headers = {"X-Tenant-ID": str(tenant)}
        assert (await client.put(path, headers=headers, json=edit)).status_code == 403
        revoked = False
        assert (await client.put(path, headers={"X-Tenant-ID": str(other)}, json=edit)).status_code == 404
        saved = await client.put(path, headers=headers, json=edit)
        assert saved.status_code == 200, saved.text
        assert saved.json()["policy"]["decode_lower_tolerance"] == 0.15
        assert saved.json()["policy"]["max_relative_spread"] == defaults["max_relative_spread"]
        assert policies[tenant]["changed_by"] == "operator"
        assert policies[tenant]["reason"] == "Synthetic test"
        assert (await client.put(path, headers=headers, json=edit)).status_code == 409
        cleared = await client.put(path, headers=headers, json={
            "expected_revision": saved.json()["edit_revision"], "reason": "Reset",
            "tolerances": None,
        })
        assert cleared.status_code == 200, cleared.text
        assert cleared.json()["policy"] == defaults
        assert policies.keys() == {tenant}


def test_measurement_history_keeps_old_and_pending_runs_visible(device):
    from hypermesh_service.certification_admin import measurement_history

    now = datetime.now(UTC)
    device.environment_changed_at = None
    base = {"id": uuid.uuid4(), "suite_id": "sustained-decode-v3", "runtime": "nvidia",
            "catalog_id": "model", "created_at": now - timedelta(hours=1)}
    jobs = [SimpleNamespace(**base, status=status, environment_hash=environment, completed_at=completed)
            for status, environment, completed in [
                ("pending", device.observed_environment_hash, None),
                ("failed", "old-environment", now),
                ("passed", device.observed_environment_hash, now - timedelta(days=31)),
                ("passed", device.observed_environment_hash, now),
            ]]
    assert [row["coverage"] for row in measurement_history(device, jobs, now)] == [
        "pending", "incompatible_environment", "stale", "current_environment",
    ]


def test_unbenchable_reason_is_bounded():
    from hypermesh_service.domain.models import JobResultBody
    assert JobResultBody(passed=False, unbenchable_reason="runtime_rejected").unbenchable_reason
    with pytest.raises(ValueError):
        JobResultBody(passed=False, unbenchable_reason="x" * 97)
