"""Fleet API contracts for tenant, network, owner, and artifact bindings."""

import secrets
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import httpx
import jwt
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker

from api.core.config import settings
from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt
from hypermesh_service import fleet_benchmarks as execution
from hypermesh_service import fleet_management as fleet
from hypermesh_service import lab_hosts
from hypermesh_service.cert_workload import agent_workload
from hypermesh_service.models import HypermeshDevice, HypermeshJob, HypermeshModelRevision, HypermeshModelValidation
from sqlalchemy import select
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore
from test_host_registration_postgres import account, headers

BASE = "/api/v1/hypermesh/fleet"
IMAGE = "ghcr.io/hyperme-sh/fleet-test-runtime:test"
ENVIRONMENT = "sha256:" + "e" * 64


def admin_headers(person, *, network="hyperme.sh"):
    token = mint_tenant_session_jwt(
        claims={"sub": person["subject"], "azp": "controlplane-frontend",
                "realm_access": {"roles": ["network:admin"]}, "amr": ["pwd"]},
        tenant_id=person["tenant_id"],
    )
    secret = settings.usable_api_key_exchange_secret()
    claims = jwt.decode(token, secret, algorithms=["HS256"])
    claims.update(scope_kind="network", scope_version=1, network_id=network)
    token = jwt.encode(claims, secret, algorithm="HS256")
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": str(person["tenant_id"])}


@pytest.fixture
async def endpoint(async_engine, monkeypatch):
    monkeypatch.setenv("HYPERMESH_NETWORK_ID", "hyperme.sh")
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/hyperme-sh/fleet-test-runtime"]')
    monkeypatch.setattr(settings, "api_key_exchange_jwt_secret", secrets.token_urlsafe(32))
    maker = async_sessionmaker(async_engine, expire_on_commit=False, autoflush=False)
    monkeypatch.setattr(lab_hosts, "get_session_maker", lambda: maker)

    authorized = set()

    async def current(request, tenant, subject, *, network):
        if (tenant, subject, network) not in authorized:
            raise HTTPException(403, "Network administration was revoked")

    monkeypatch.setattr(fleet, "require_current_network_operator", current)
    app = FastAPI()
    app.include_router(fleet.router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://plane.test") as client:
        yield client, maker, authorized


async def device_for(maker, person):
    row = HypermeshDevice(
        id=uuid4(), tenant_id=person["tenant_id"], host_org_id=person["org_id"],
        class_id="agx-large", host_name="synthetic-" + uuid4().hex[:8], serial="fixture:" + str(uuid4()),
        path_a={"sku": "AGX", "vendor": "NVIDIA", "module": "Orin", "intake_result": "accepted", "identity": "synthetic"},
        path_b_state="green", loaded_instance_state="none", enrolled=True, sell_state="selling",
        role="host", host_type="model", lab=False, created_at=datetime.now(UTC),
        observed_environment_hash=ENVIRONMENT, certified_environment_hash=ENVIRONMENT,
        last_path_b_at=datetime.now(UTC),
    )
    async with maker() as session, session.begin():
        session.add(row)
    return row


async def change(client, role, auth, selector, action, *, request_id=None):
    body = {"selector": selector, "action": action}
    preview = await client.post(f"{BASE}/{role}/actions/preview", headers=auth, json=body)
    assert preview.status_code == 200, preview.text
    body.update(request_id=str(request_id or uuid4()), target_digest=preview.json()["target_digest"])
    response = await client.put(f"{BASE}/{role}/actions", headers=auth, json=body)
    assert response.status_code == 200, response.text
    return response.json(), body


def model():
    return {
        "revision_id": str(uuid4()), "model_id": "fixture-model", "title": "Synthetic fixture model",
        "file_hash": "sha256:" + "a" * 64, "source_ref": "FyberLabs/synthetic@" + "b" * 40 + "/test.gguf",
        "size_bytes": 1024, "context_tokens": 4096, "runtime": "nvidia",
        "runtime_image": IMAGE, "classes": ["agx-large"], "bundles": ["thin-v1", "pack-v1"],
    }


@pytest.mark.integration
async def test_admin_and_leaser_scope_and_idempotence(endpoint):
    client, maker, authorized = endpoint
    first = await account(maker)
    other = await account(maker, tenant_id=first["tenant_id"])
    foreign = await account(maker)
    own, sibling, external = [await device_for(maker, person) for person in (first, other, foreign)]
    owner_auth = headers(first, "controlplane-frontend")
    admin = admin_headers(first)
    authorized.add((first["tenant_id"], first["subject"], "hyperme.sh"))
    selector = {"class_id": "agx-large"}
    pause = {"kind": "pause", "held": True}
    for forbidden in (sibling.id, external.id):
        response = await client.post(f"{BASE}/leaser/actions/preview", headers=owner_auth, json={
            "selector": {"device_ids": [str(own.id), str(forbidden)]}, "action": pause,
        })
        assert response.status_code == 404
    refused = await client.post(f"{BASE}/admin/actions/preview", headers=admin_headers(first, network="another.test"),
                                json={"selector": selector, "action": pause})
    assert refused.status_code == 403
    refused = await client.post(f"{BASE}/admin/actions/preview", headers=owner_auth,
                                json={"selector": selector, "action": pause})
    assert refused.status_code == 403
    denied = await client.post(f"{BASE}/leaser/actions/preview", headers=owner_auth,
                               json={"selector": selector, "action": {"kind": "benchmark", "revision_id": str(uuid4()), "bundle": "pack-v1"}})
    assert denied.status_code == 403
    denied = await client.post(f"{BASE}/admin/actions/preview", headers=admin,
                               json={"selector": selector, "action": {"kind": "retire"}})
    assert denied.status_code == 403
    leaser, body = await change(client, "leaser", owner_auth, selector, pause)
    assert [row["device_id"] for row in leaser["targets"]] == [str(own.id)]
    retry = await client.put(f"{BASE}/leaser/actions", headers=owner_auth, json=body)
    assert retry.json() == leaser
    conflicting = await client.put(f"{BASE}/leaser/actions", headers=owner_auth,
                                   json=body | {"action": {"kind": "pause", "held": False}})
    assert conflicting.status_code == 409
    for outsider in (other, foreign):
        hidden = await client.get(f"{BASE}/leaser/actions/{leaser['request_id']}",
                                  headers=headers(outsider, "controlplane-frontend"))
        assert hidden.status_code == 404
    group, _ = await change(client, "admin", admin, selector, pause)
    assert {row["device_id"] for row in group["targets"]} == {str(own.id), str(sibling.id)}
    view = await client.get(f"{BASE}/leaser/actions/{group['request_id']}", headers=owner_auth)
    assert view.status_code == 200
    assert "selector" not in view.json()["terms"]
    assert [target["device_id"] for target in view.json()["targets"]] == [str(own.id)]
    await change(client, "leaser", owner_auth, selector, {"kind": "pause", "held": False})
    async with maker() as session:
        stored = await session.get(HypermeshDevice, own.id)
        assert not stored.admin_selling_hold and not stored.leaser_selling_hold
        resume_jobs = await session.scalars(select(HypermeshJob).where(
            HypermeshJob.tenant_id == first["tenant_id"], HypermeshJob.device_id == own.id,
            HypermeshJob.kind == "sell_pause",
        ))
        assert any(job.status == "pending" and job.until is not None for job in resume_jobs.all())
        assert not (await session.get(HypermeshDevice, external.id)).admin_selling_hold
    failed, body = await change(client, "leaser", owner_auth, selector, {"kind": "pause", "held": True})
    job_id = next(UUID(row["job_id"]) for row in failed["targets"] if row["job_id"])
    now = datetime.now(UTC)
    async with maker() as session, session.begin():
        job = await session.get(HypermeshJob, job_id)
        job.status = "failed"
        job.completed_at = now
        job.dispatch_skip_reason = "host-reported failure"
    view = await client.get(f"{BASE}/leaser/actions/{failed['request_id']}", headers=owner_auth)
    target = next(row for row in view.json()["targets"] if row["device_id"] == str(own.id))
    assert target["state"] == "retryable"
    assert target["reason"] == "host-reported failure"
    authorized.clear()
    denied = await client.get(f"{BASE}/admin/actions/{group['request_id']}", headers=admin)
    assert denied.status_code == 403


@pytest.mark.integration
async def test_benchmark_honors_model_block_and_freezes_pins(endpoint, migrated_postgres):
    client, maker, authorized = endpoint
    first = await account(maker)
    second = await account(maker, tenant_id=first["tenant_id"])
    blocked, eligible = await device_for(maker, first), await device_for(maker, second)
    validating = await device_for(maker, second)
    authorized.add((first["tenant_id"], first["subject"], "hyperme.sh"))
    admin, leaser = admin_headers(first), headers(first, "controlplane-frontend")
    item = model()
    invalid = await client.put(f"{BASE}/admin/models", headers=admin, json=item | {
        "runtime_image": "ghcr.io/other/untrusted:test",
    })
    assert invalid.status_code == 422
    forbidden = await client.put(f"{BASE}/admin/models", headers=leaser, json=item)
    assert forbidden.status_code == 403
    preview = await client.post(f"{BASE}/admin/models/preview", headers=admin, json=item)
    assert preview.status_code == 200, preview.text
    assert len(preview.json()["affected_hosts"]["agx-large"]) == 3
    assert (await client.put(f"{BASE}/admin/models", headers=admin, json=item)).status_code == 200
    changed = await client.put(f"{BASE}/admin/models", headers=admin,
                               json=item | {"file_hash": "sha256:" + "c" * 64})
    assert changed.status_code == 409
    selector = {"class_id": "agx-large"}
    await change(client, "leaser", leaser, selector,
                 {"kind": "model-block", "model_id": item["model_id"], "blocked": True})
    plan, _ = await change(client, "admin", admin, selector, {
        "kind": "benchmark", "revision_id": item["revision_id"], "bundle": "pack-v1",
        "interval_seconds": 3600,
    })
    assert all(target["state"] == "queued" for target in plan["targets"])
    assert await execution.claim_next(blocked) is None
    validation_now = datetime.now(UTC)
    revision = uuid4()
    async with maker() as session, session.begin():
        session.add(HypermeshModelRevision(
            id=revision, tenant_id=first["tenant_id"], owner_sub=first["subject"], request_id=uuid4(),
            name="Synthetic private model", license="fixture", size_bytes=1024, state="sealed",
            manifest=[], storage_account="fixture", storage_container="fixture",
            created_at=validation_now, expires_at=validation_now + timedelta(hours=1),
        ))
        await session.flush()
        session.add(HypermeshModelValidation(
            id=uuid4(), tenant_id=first["tenant_id"], owner_sub=first["subject"], revision_id=revision,
            request_id=uuid4(), profile_id="fixture", target={}, target_sha256="a" * 64,
            lab_job_id=uuid4(), lab_device_id=validating.id, state="planned", created_at=validation_now,
            expires_at=validation_now + timedelta(hours=1),
        ))
    assert await execution.claim_next(validating) is None
    job = await execution.claim_next(eligible)
    assert job.file_hash == item["file_hash"] and job.lab_binding["model_revision"] == item["revision_id"]
    assert (await execution.claim_next(eligible)).id == job.id
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert eligible.id in store._persist.reserved_lab_devices(first["tenant_id"])
    host = store.devices_for(first["tenant_id"])[eligible.id]
    workload = agent_workload(store, host, job)
    assert workload.file_hash == item["file_hash"] and workload.certification_context_tokens == 4096
    assert workload.image_ref == IMAGE and workload.suite_id == "pack-v1"
    assert fleet.benchmark_state(job, job.until)[0] == "retryable"
    assert await execution.dispatchable(host, job)
    history = await client.get(f"{BASE}/admin/actions/{plan['request_id']}/runs", headers=admin)
    assert history.json()[0]["artifact"]["model_revision"] == item["revision_id"]
    hidden = await client.get(f"{BASE}/leaser/actions/{plan['request_id']}/runs", headers=leaser)
    assert hidden.status_code == 200 and hidden.json() == []
    now = datetime.now(UTC)
    from hypermesh_service.leases import apply_job_result
    from hypermesh_service.scorecard import record_scorecard

    record_scorecard(store, first["tenant_id"], host, catalog_id=item["model_id"], image_hash=item["file_hash"],
                     runtime="nvidia", prompt_pack="pack-v1", sample_ms=1000, decode_tok_s=23,
                     sustained=True, thermal_c=None, image_ref=IMAGE, environment_hash=ENVIRONMENT,
                     certification_job_id=job.id)
    result = await apply_job_result(store, first["tenant_id"], job, passed=True,
                                    image_hash=item["file_hash"], environment_hash=ENVIRONMENT)
    assert result.status.value == "passed"
    assert result.certification_evidence["decode_tok_s"] == 23
    assert store.devices_for(first["tenant_id"])[eligible.id].last_path_b_at == host.last_path_b_at
    assert await execution.claim_next(eligible, now=now + timedelta(seconds=1)) is None
    second_owner = headers(second, "controlplane-frontend")
    targeted = {"device_ids": [str(eligible.id)]}
    await change(client, "leaser", second_owner, targeted,
                 {"kind": "model-block", "model_id": item["model_id"], "blocked": True})
    assert await execution.claim_next(eligible, now=now + timedelta(hours=1, seconds=2)) is None
    status = await client.get(f"{BASE}/admin/actions/{plan['request_id']}", headers=admin)
    current = next(row for row in status.json()["targets"] if row["device_id"] == str(eligible.id))
    assert current["state"] == "queued" and current["reason"] == "model-blocked-by-leaser"
    assert current["measurement"]["decode_tok_s"] == 23
    await change(client, "leaser", second_owner, targeted,
                 {"kind": "model-block", "model_id": item["model_id"], "blocked": False})
    follow_up = await execution.claim_next(eligible, now=now + timedelta(hours=2, seconds=3))
    assert follow_up is not None and follow_up.id != job.id
    cancelled = await client.put(f"{BASE}/admin/actions/{plan['request_id']}/cancel", headers=admin)
    assert cancelled.status_code == 200


@pytest.mark.integration
async def test_leaser_software_and_retirement_use_owned_target(endpoint, monkeypatch, migrated_postgres):
    client, maker, _ = endpoint
    first = await account(maker)
    second = await account(maker, tenant_id=first["tenant_id"])
    own, other = await device_for(maker, first), await device_for(maker, second)
    auth = headers(first, "controlplane-frontend")
    selector = {"class_id": "agx-large"}
    await change(client, "leaser", auth, selector, {"kind": "pause", "held": True})
    software, _ = await change(client, "leaser", auth, selector, {"kind": "software", "command": {
        "action": "update", "expected_sha256": "a" * 64, "target_sha256": "b" * 64,
        "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }})
    assert len(software["targets"]) == 1 and software["targets"][0]["state"] == "queued"
    from hypermesh_service import deenroll
    from hypermesh_service.interfaces.api import routes
    from hypermesh_service.models import HypermeshSoftwareCommand

    async with maker() as session:
        command = await session.get(HypermeshSoftwareCommand, UUID(software["targets"][0]["job_id"]))
        assert command.device_id == own.id and command.status == "pending"
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    monkeypatch.setattr(routes, "_store", lambda request: store)
    monkeypatch.setattr(routes, "_payment", lambda request: None)
    calls = []

    async def retire(_store, tenant, device_id, *, payment, actor, reason):
        calls.append((tenant, device_id, actor, reason))
        async with maker() as session, session.begin():
            row = await session.get(HypermeshDevice, device_id)
            row.archived_at, row.enrolled = datetime.now(UTC), False

    monkeypatch.setattr(deenroll, "deenroll_device", retire)
    retired, body = await change(client, "leaser", auth, selector, {"kind": "retire"})
    assert retired["targets"][0]["state"] == "completed"
    retry = await client.put(f"{BASE}/leaser/actions", headers=auth, json=body)
    assert retry.status_code == 200
    assert calls == [(first["tenant_id"], own.id, f"session:{first['subject']}", "fleet_retirement")]
    async with maker() as session:
        assert (await session.get(HypermeshDevice, other.id)).enrolled


def test_selector_requires_a_single_bounded_scope():
    for fields in ({}, {"class_id": "agx-large", "device_ids": [uuid4()]}, {"device_ids": [UUID(int=1)] * 2}):
        with pytest.raises(ValueError):
            fleet.Selector.model_validate(fields)


def test_automatic_refresh_and_retry():
    from types import SimpleNamespace as Obj
    from hypermesh_service.automatic_fleet import needs_refresh, refresh_due, retry_time

    now = datetime.now(UTC)
    plan = Obj(terms={"automatic_class": "thor", "action": {"interval_seconds": None}}, cancelled_at=None)
    job = Obj(status="passed", environment_hash=ENVIRONMENT, created_at=now,
              lab_binding={"hardware_shape_signature": "shape"})
    device = Obj(observed_environment_hash=ENVIRONMENT, hardware_shape_signature="shape")
    assert not needs_refresh(job, device, now)
    assert retry_time(plan, job, now) is None
    assert needs_refresh(job, device, now + timedelta(seconds=1))
    device.observed_environment_hash = "changed"
    assert needs_refresh(job, device, now)
    job.status = "failed"
    assert retry_time(plan, job, now) == now + timedelta(hours=1)
    target = Obj(state="retryable", next_at=now + timedelta(hours=1))
    assert refresh_due(target, job, device, now)
    target.state = "queued"
    assert not refresh_due(target, job, device, now)
    target.state = "retryable"
    device.observed_environment_hash = ENVIRONMENT
    assert not refresh_due(target, job, device, now)
    device.hardware_shape_signature = "new-shape"
    assert refresh_due(target, job, device, now)
    assert not refresh_due(target, None, device, now)
    plan.cancelled_at = now
    assert retry_time(plan, job, now) is None


@pytest.mark.integration
async def test_automatic_late_lab_and_cancellation(endpoint):
    from hypermesh_service.models import HypermeshLabHostDesignation, HypermeshDevice
    client, maker, authorized = endpoint
    first = await account(maker)
    tenant = first["tenant_id"]
    authorized.add((tenant, first["subject"], "hyperme.sh"))
    admin = admin_headers(first)
    from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
    item = model() | {"automatic_bundle": "thin-v1", "runtime_image": SEEDED_LLAMA_RUNTIME}
    url = f"{BASE}/admin/models"
    assert (await client.put(url, headers=admin, json=item)).status_code == 422
    item["approval"] = dict(verifier_public_key="a" * 64, runner_version="bench-1",
                            runtime_sha256="c" * 64, min_sample_ms=1000, min_rate=1, task="chat")
    for _ in range(2):
        response = await client.put(url, headers=admin, json=item)
        assert response.status_code == 200, response.text
    from sqlalchemy import delete
    from hypermesh_service.fleet_reconciliation import restore_test_plans
    from hypermesh_service import fleet_reconciliation
    async with maker() as session, session.begin():
        await session.execute(delete(fleet.FleetPlan).where(
            fleet.FleetPlan.tenant_id == tenant, fleet.FleetPlan.kind == "benchmark"))
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fleet_reconciliation, "MARKETPLACE_TENANT_ID", tenant)
        patch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
        await restore_test_plans()
        await restore_test_plans()
    device = await device_for(maker, first)
    assert await execution.claim_next(device) is None
    async with maker() as session, session.begin():
        row = await session.get(HypermeshDevice, device.id)
        row.lab = True
        session.add(HypermeshLabHostDesignation(
            id=uuid4(), tenant_id=tenant, device_id=device.id, previous_lab=False,
            lab=True, actor_subject=first["subject"], reason="fixture", created_at=datetime.now(UTC)))
    plans = (await client.get(f"{BASE}/admin/automatic/agx-large", headers=admin)).json()["plans"]
    assert len(plans) == 1
    job = await execution.claim_next(device)
    assert job and (await execution.claim_next(device)).id == job.id
    cancel = f"{BASE}/admin/actions/{plans[0]['request_id']}/cancel"
    assert (await client.put(cancel, headers=admin)).status_code == 200
    assert not await execution.dispatchable(device, job)
    assert (await client.put(url, headers=admin, json=item)).status_code == 200
    status = (await client.get(f"{BASE}/admin/automatic/agx-large", headers=admin)).json()
    assert not status["plans"]
    assert {"model_id": item["model_id"], "reason": "cancelled"} in status["gaps"]


def test_recovery_requires_explicit_valid_admin_approval(monkeypatch):
    from types import SimpleNamespace
    from hypermesh_service.fleet_reconciliation import approved_model
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/hyperme-sh/fleet-test-runtime"]')
    terms = model()
    row = SimpleNamespace(terms=terms, id=UUID(terms["revision_id"]), subject="operator",
                          owner_id=None, kind="model", cancelled_at=None)
    assert approved_model(row) is None
    terms["approval"] = dict(verifier_public_key="a"*64, runner_version="bench-1",
                             runtime_sha256="c"*64, min_sample_ms=1000, min_rate=1, task="chat")
    assert approved_model(row) is None
    terms["automatic_bundle"] = "thin-v1"
    assert approved_model(row)
    row.owner_id = uuid4()
    assert approved_model(row) is None
    row.owner_id = None
    monkeypatch.setenv("PLANE_FLEET_ED25519_PUBLIC_KEY", "b"*64)
    assert approved_model(row) is None


def test_verifier_assignment_contract(monkeypatch):
    from types import SimpleNamespace as Obj
    from datetime import UTC, datetime, timedelta
    from uuid import uuid4
    from fastapi import HTTPException
    from starlette.datastructures import Headers
    from hypermesh_service import verifier_assignment as verifier
    from hypermesh_service.fleet_management import AssignmentLookup

    body = AssignmentLookup(tenant_id=uuid4(), device_id=uuid4(), job_id=uuid4(),
                            environment="test", network="hyperme.sh")
    token = secrets.token_hex(32)
    monkeypatch.setenv(verifier.CREDENTIAL_SETTING, token)
    monkeypatch.setenv("PLANE_ORACLES_ASSIGNMENT_TENANT", str(body.tenant_id))
    monkeypatch.setenv("PLANE_ORACLES_ASSIGNMENT_ENVIRONMENT", "test")
    monkeypatch.setenv("HYPERMESH_NETWORK_ID", body.network)
    request = Obj(headers=Headers({"authorization": "Bearer " + token}))
    verifier.authorize(request, body)
    with pytest.raises(HTTPException):
        verifier.authorize(Obj(headers=Headers()), body)
    for key, wrong in [("environment", "production"), ("tenant_id", uuid4()), ("network", "other")]:
        with pytest.raises(HTTPException):
            verifier.authorize(request, body.model_copy(update={key: wrong}))
    now, revision, lease = datetime.now(UTC), uuid4(), uuid4()
    plan = Obj(id=uuid4(), network=body.network, terms={"action": {"revision_id": str(revision)}})
    device = Obj(host_org_id=uuid4(), class_id="agx-large", hardware_shape_signature="shape",
                 observed_environment_hash="env")
    monkeypatch.setattr(verifier, "postponed", lambda d: False)
    job = Obj(id=body.job_id, device_id=body.device_id, tenant_id=body.tenant_id,
              environment_hash="env", until=now + timedelta(seconds=30), catalog_id="llama",
              runtime="nvidia", image_ref="image", suite_id="thin-v1", file_hash="hash",
              lab_binding=dict(approval={"task": "chat"}, network=plan.network,
                  fleet_plan_id=str(plan.id), benchmark_lease_id=str(lease), backend="cuda-jetson",
                  model_revision=str(revision), owner_id=str(device.host_org_id),
                  class_id=device.class_id, hardware_shape_signature="shape"))
    assert verifier.current(job, device, plan, revision, lease, now)
    assert not verifier.current(job, device, plan, uuid4(), lease, now)
    assert not verifier.current(job, device, plan, revision, lease, job.until)
    assert "owner_id" not in verifier.evidence(body, job)
    assert verifier.evidence(body, job)["revision_id"] == str(revision)
    assert "cancelled_at IS NULL" in str(verifier.active_query(body, now))


@pytest.mark.integration
async def test_initial_reviewed_revision(endpoint, monkeypatch):
    from hypermesh_service import initial_benchmarks as initial

    client, maker, authorized = endpoint
    person = await account(maker)
    tenant = person["tenant_id"]
    admin = admin_headers(person)
    url = f"{BASE}/admin/models/test-initial"
    monkeypatch.setattr(initial, "MARKETPLACE_TENANT_ID", tenant)
    monkeypatch.setenv("PLANE_ORACLES_ASSIGNMENT_TENANT", str(tenant))
    monkeypatch.setenv("PLANE_ORACLES_ASSIGNMENT_ENVIRONMENT", "test")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    authorized.add((tenant, person["subject"], "hyperme.sh"))
    assert (await client.get(url, headers=admin)).status_code == 403
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    drafts = (await client.get(url, headers=admin)).json()["drafts"]
    assert [d["model_id"] for d in drafts[:2]] == ["llama-3.1-8b-q4", "llama-3.1-8b-q4-nx"]
    item = drafts[0] | dict(revision_id=str(uuid4()), bundles=["thin-v1"], automatic_bundle="thin-v1")
    assert (await client.put(url, headers=admin, json=item)).status_code == 422
    item["approval"] = dict(algorithm="Ed25519", verifier_public_key="a" * 64, runner_version="bench-1",
                            runtime_sha256="c" * 64, min_sample_ms=1000, min_rate=1, task="chat")
    monkeypatch.delenv("PLANE_FLEET_ED25519_PUBLIC_KEY", raising=False)
    assert (await client.put(url, headers=admin, json=item)).status_code == 422
    monkeypatch.setenv("PLANE_FLEET_ED25519_PUBLIC_KEY", "a" * 64)
    import json
    monkeypatch.setenv("PLANE_TEST_REVIEWED_REVISIONS", json.dumps([item, item]))
    assert (await client.get(url, headers=admin)).status_code == 409
    monkeypatch.setenv("PLANE_TEST_REVIEWED_REVISIONS", json.dumps([item]))
    offered = (await client.get(url, headers=admin)).json()["reviewed_revisions"]
    assert [model["revision_id"] for model in offered] == [item["revision_id"]]
    assert (await client.get(f"{BASE}/admin/models", headers=admin)).json() == []
    receipt = await client.put(url, headers=admin, json=offered[0])
    assert receipt.status_code == 200, receipt.text
    replay = await client.put(url, headers=admin, json=receipt.json()["revision"])
    assert replay.json() == receipt.json()
    changed = item | {"revision_id": str(uuid4())}
    assert (await client.put(url, headers=admin, json=changed)).status_code == 409
    authorized.clear()
    assert (await client.put(url, headers=admin, json=item)).status_code == 403


@pytest.mark.integration
async def test_managed_fixture_pending_slots(endpoint, monkeypatch):
    from types import SimpleNamespace
    from sqlalchemy import select
    from hypermesh_service import managed_lab_fixture as fixture
    _, maker, _ = endpoint
    person = await account(maker)
    monkeypatch.setattr(fixture, "TENANT", str(person["tenant_id"]))
    monkeypatch.setattr(fixture, "PRIMARY", str(person["org_id"]))
    classes = {key: SimpleNamespace(id=key, vendor="fixture", sku=key, module=key)
               for key in fixture.CLASSES.values()}
    async with maker() as session, session.begin():
        async def prepare():
            await session.run_sync(fixture.prepare_slots, classes, list(fixture.CLASSES))
            return list(await session.scalars(select(HypermeshDevice).where(
                HypermeshDevice.tenant_id == person["tenant_id"])))

        rows = await prepare()
        assert len(rows) == 5
        assert {d.serial for d in rows} == {"managed-fleet:shared:" + alias for alias in fixture.CLASSES}
        assert all(not d.enrolled and not d.lab and d.sell_state == "n/a" and not d.enroll_token_hash
                   and not d.device_secret_hash and d.path_a["intake_result"] == "pending" for d in rows)
        rows[0].archived_at = datetime.now(UTC)
        rows[1].enroll_token_hash = "a" * 64
        await session.flush()
        ids = {row.id for row in rows}
        session.expire_all()
        again = await prepare()
        assert {row.id for row in again} == ids
        assert any(row.enroll_token_hash == "a" * 64 for row in again)


@pytest.mark.integration
async def test_shared_lab_dispatch_requires_capacity(endpoint, migrated_postgres):
    from unittest.mock import AsyncMock, Mock
    from types import SimpleNamespace
    client, maker, authorized = endpoint
    person = await account(maker)
    host = await device_for(maker, person)
    async with maker() as session, session.begin():
        row = await session.get(HypermeshDevice, host.id)
        row.serial = "managed-fleet:shared:agx64-1"
    admin = admin_headers(person)
    authorized.add((person["tenant_id"], person["subject"], "hyperme.sh"))
    item = model()
    assert (await client.put(f"{BASE}/admin/models", headers=admin, json=item)).status_code == 200
    await change(client, "admin", admin, {"class_id": "agx-large"}, {
        "kind": "benchmark", "revision_id": item["revision_id"], "bundle": "pack-v1",
        "interval_seconds": 3600,
    })
    now = datetime.now(UTC)
    assert await execution.claim_next(host, now=now) is None
    capacity = SimpleNamespace(devices={(host.tenant_id, host.id)}, covers=Mock(return_value=True),
                               reserve=AsyncMock(side_effect=HTTPException(409)))
    now += execution.RECHECK + timedelta(seconds=1)
    job = await execution.claim_next(host, now=now, capacity=capacity)
    assert not await execution.dispatchable(host, job)
    assert not await execution.dispatchable(host, job, capacity=capacity)
    capacity.reserve.side_effect = None
    assert await execution.dispatchable(host, job, capacity=capacity)
    assert str(capacity.reserve.call_args.args[0].id) == job.lab_binding["benchmark_lease_id"]

    from hypermesh_service.shared_capacity import _capacity_released
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    lease_id = UUID(job.lab_binding["benchmark_lease_id"])
    assert not _capacity_released(store, host.tenant_id, host.id, lease_id)
    execution.record_result(store, host, job, passed=False, image_hash=None, environment_hash=ENVIRONMENT,
                            now=now + timedelta(seconds=1))
    await execution.claim_next(host, now=now + timedelta(seconds=2), capacity=capacity)
    assert _capacity_released(store, host.tenant_id, host.id, lease_id)
