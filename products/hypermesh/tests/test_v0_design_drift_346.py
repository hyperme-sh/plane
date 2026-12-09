"""Contract tests for Plane configuration and service behavior."""

from __future__ import annotations

import hashlib
import importlib
import re
import secrets
import uuid
from datetime import UTC, datetime
from uuid import UUID
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import select

from api.core.config import settings
from controlplane_identity.security.tenant_session_jwt import mint_tenant_session_jwt
from hypermesh_service import fleet_benchmarks, fleet_management
from hypermesh_service.accounting import configured
from hypermesh_service.gateway_control import router as gateway_control_router
from hypermesh_service.lab_hosts import transaction
from hypermesh_service.models import FleetPlan, HypermeshDevice, HypermeshGateway, HypermeshJob, HypermeshLease
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.runtime_images import runtime_image
from hypermesh_service.store import HypermeshStore
from test_host_registration_postgres import account, headers

from test_fleet_management import endpoint as endpoint

PACKAGE_ROOT = Path(__file__).resolve().parents[1] / "src" / "hypermesh_service"


def _service_exchange(tenant_id: uuid.UUID) -> dict[str, str]:
    from controlplane_identity.security.api_key_exchange_jwt import mint_api_key_session_jwt

    token = mint_api_key_session_jwt(
        key_record_id=uuid.uuid4(), tenant_id=tenant_id, scopes=[], purpose="service",
    )
    return {"Authorization": f"Bearer {token}", "X-Tenant-ID": str(tenant_id)}


@pytest.mark.asyncio
async def test_fleet_pause_enqueues_sell_job_not_hold(endpoint):
    client, maker, _ = endpoint
    person = await account(maker)
    device = HypermeshDevice(
        id=uuid.uuid4(), tenant_id=person["tenant_id"], host_org_id=person["org_id"],
        class_id="agx-large", host_name="pause-" + uuid.uuid4().hex[:8], serial="fixture:" + str(uuid.uuid4()),
        path_a={"sku": "AGX", "vendor": "NVIDIA", "module": "Orin", "intake_result": "accepted", "identity": "synthetic"},
        path_b_state="green", loaded_instance_state="none", enrolled=True, sell_state="selling",
        role="host", host_type="model", lab=False, created_at=datetime.now(UTC),
        observed_environment_hash="sha256:" + "e" * 64, certified_environment_hash="sha256:" + "e" * 64,
        last_path_b_at=datetime.now(UTC),
    )
    async with maker() as session, session.begin():
        session.add(device)
    owner = headers(person, "controlplane-frontend")
    body = {"selector": {"device_ids": [str(device.id)]}, "action": {"kind": "pause", "held": True}}
    preview = await client.post("/api/v1/hypermesh/fleet/leaser/actions/preview", headers=owner, json=body)
    assert preview.status_code == 200, preview.text
    applied = await client.put("/api/v1/hypermesh/fleet/leaser/actions", headers=owner, json=body | {
        "request_id": str(uuid.uuid4()),
        "target_digest": preview.json()["target_digest"],
    })
    assert applied.status_code == 200, applied.text
    async with maker() as session:
        row = await session.get(HypermeshDevice, device.id)
        assert not row.admin_selling_hold and not row.leaser_selling_hold
        job = await session.scalar(select(HypermeshJob).where(
            HypermeshJob.tenant_id == person["tenant_id"],
            HypermeshJob.device_id == device.id,
            HypermeshJob.kind == "sell_pause",
            HypermeshJob.status == "pending",
        ))
        assert job is not None and job.until is None


@pytest.mark.asyncio
async def test_fleet_rejects_service_and_internal_credentials(endpoint):
    client, maker, _ = endpoint
    person = await account(maker)
    pause = {"selector": {"class_id": "agx-large"}, "action": {"kind": "pause", "held": True}}
    service = await client.post(
        "/api/v1/hypermesh/fleet/leaser/actions/preview",
        headers=_service_exchange(person["tenant_id"]),
        json=pause,
    )
    assert service.status_code == 403
    internal = {
        "X-Internal-Token": settings.hypermesh_internal_token,
        "X-Tenant-ID": str(person["tenant_id"]),
    }
    refused = await client.post("/api/v1/hypermesh/fleet/leaser/actions/preview", headers=internal, json=pause)
    assert refused.status_code == 403


def test_no_internal_sell_state_pause_writes():
    pattern = re.compile(r'sell_state\s*=\s*["\']paused["\']|\.values\(sell_state\s*=\s*["\']paused')
    offenders = []
    for path in PACKAGE_ROOT.rglob("*.py"):
        text = path.read_text()
        for lineno, line in enumerate(text.splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{path.name}:{lineno}:{line.strip()}")
    assert not offenders


@pytest.mark.parametrize("tag", ["test", "v0.1.8"])
def test_runtime_image_accepts_public_llama_tag_without_deployment_allowlist(monkeypatch, tag):
    monkeypatch.delenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", raising=False)
    image = f"ghcr.io/hyperme-sh/llama-runtime:{tag}"
    assert runtime_image(image) == image


@pytest.mark.parametrize("repository", [
    "ghcr.io/hyperme-sh/llama-runtime",
    "ghcr.io/hyperme-sh/fleet-test-runtime",
])
def test_runtime_image_refuses_sha256_digest(monkeypatch, repository):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/hyperme-sh/fleet-test-runtime"]')
    with pytest.raises(ValueError, match="approved repository and explicit tag"):
        runtime_image(f"{repository}@sha256:" + "a" * 64)


def test_accounting_ignores_legacy_billing_url(monkeypatch):
    monkeypatch.setenv("ACCOUNTING_BACKEND", "internal")
    monkeypatch.setenv("ACCOUNTING_DATABASE_URL", "postgresql://unit:unit@127.0.0.1:1/unused")
    monkeypatch.setenv("PAYMENT_SERVICE_BASE_URL", "http://legacy-billing.test")
    assert configured() is not None


def test_tenant_and_host_registration_decode_with_identity_jwt():
    tenant = importlib.import_module("hypermesh_service.tenant")
    host_registration = importlib.import_module("hypermesh_service.host_registration")
    tenant_source = Path(tenant.__file__).read_text()
    host_source = Path(host_registration.__file__).read_text()
    assert "controlplane_identity.security.tenant_session_jwt" in tenant_source
    assert "controlplane_identity.security.tenant_session_jwt" in host_source
    token = mint_tenant_session_jwt(claims={"sub": str(uuid.uuid4())}, tenant_id=uuid.uuid4())
    assert tenant._bound_jwt_claims(token) is not None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_benchmark_assign_creates_self_use_lease(endpoint, migrated_postgres):
    client, maker, _ = endpoint
    person = await account(maker)
    from test_fleet_management import device_for, model as model_revision, admin_headers

    device = await device_for(maker, person)
    item = model_revision()
    now = datetime.now(UTC)
    async with transaction(person["tenant_id"]) as session, session.begin():
        session.add(FleetPlan(
            tenant_id=person["tenant_id"], network="hyperme.sh", id=uuid.uuid4(),
            owner_id=None, subject=person["subject"], kind="model", terms=item,
            created_at=now,
        ))
        plan_id = uuid.uuid4()
        session.add(FleetPlan(
            tenant_id=person["tenant_id"], network="hyperme.sh", id=plan_id,
            owner_id=None, subject=person["subject"], kind="benchmark",
            terms={"action": {"kind": "benchmark", "revision_id": item["revision_id"], "bundle": "thin-v1"}},
            created_at=now,
        ))
        target = fleet_management.FleetTarget(
            tenant_id=person["tenant_id"], network="hyperme.sh", plan_id=plan_id,
            device_id=device.id, owner_id=device.host_org_id, state="queued",
            next_at=now, updated_at=now,
        )
        session.add(target)
    async with transaction(person["tenant_id"]) as session:
        locked = await session.get(HypermeshDevice, device.id)
        plan_row = await session.get(FleetPlan, (person["tenant_id"], "hyperme.sh", plan_id))
        job = await fleet_benchmarks.assign(session, locked, target, plan_row, item, now)
        assert job is not None
        lease = await session.scalar(select(HypermeshLease).where(HypermeshLease.device_id == device.id))
        assert lease is not None and lease.self_use and lease.creation_intent.get("fleet_benchmark")
        assert not locked.admin_selling_hold and not locked.leaser_selling_hold


@pytest.mark.integration
@pytest.mark.asyncio
async def test_benchmark_assign_respects_owner_selling_hold(endpoint, migrated_postgres):
    client, maker, _ = endpoint
    person = await account(maker)
    from test_fleet_management import device_for, model as model_revision

    device = await device_for(maker, person)
    item = model_revision()
    now = datetime.now(UTC)
    async with transaction(person["tenant_id"]) as session, session.begin():
        locked = await session.get(HypermeshDevice, device.id)
        locked.leaser_selling_hold = True
        plan_id = uuid.uuid4()
        session.add(FleetPlan(
            tenant_id=person["tenant_id"], network="hyperme.sh", id=plan_id,
            owner_id=None, subject=person["subject"], kind="benchmark",
            terms={"action": {"kind": "benchmark", "revision_id": item["revision_id"], "bundle": "thin-v1"}},
            created_at=now,
        ))
        target = fleet_management.FleetTarget(
            tenant_id=person["tenant_id"], network="hyperme.sh", plan_id=plan_id,
            device_id=device.id, owner_id=device.host_org_id, state="queued",
            next_at=now, updated_at=now,
        )
        session.add(target)
    async with transaction(person["tenant_id"]) as session:
        locked = await session.get(HypermeshDevice, device.id)
        plan_row = await session.get(FleetPlan, (person["tenant_id"], "hyperme.sh", plan_id))
        assert await fleet_benchmarks.assign(session, locked, target, plan_row, item, now) is None
        assert await session.scalar(select(HypermeshLease).where(HypermeshLease.device_id == device.id)) is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_benchmark_assign_skips_lease_when_host_has_pending_work(endpoint, migrated_postgres):
    client, maker, _ = endpoint
    person = await account(maker)
    from test_fleet_management import device_for, model as model_revision

    device = await device_for(maker, person)
    item = model_revision()
    now = datetime.now(UTC)
    async with transaction(person["tenant_id"]) as session, session.begin():
        session.add(HypermeshJob(
            id=uuid.uuid4(), tenant_id=person["tenant_id"], device_id=device.id,
            kind="lab_pull", status="pending", created_at=now,
        ))
        plan_id = uuid.uuid4()
        session.add(FleetPlan(
            tenant_id=person["tenant_id"], network="hyperme.sh", id=plan_id,
            owner_id=None, subject=person["subject"], kind="benchmark",
            terms={"action": {"kind": "benchmark", "revision_id": item["revision_id"], "bundle": "thin-v1"}},
            created_at=now,
        ))
        target = fleet_management.FleetTarget(
            tenant_id=person["tenant_id"], network="hyperme.sh", plan_id=plan_id,
            device_id=device.id, owner_id=device.host_org_id, state="queued",
            next_at=now, updated_at=now,
        )
        session.add(target)
    async with transaction(person["tenant_id"]) as session:
        locked = await session.get(HypermeshDevice, device.id)
        plan_row = await session.get(FleetPlan, (person["tenant_id"], "hyperme.sh", plan_id))
        assert await fleet_benchmarks.assign(session, locked, target, plan_row, item, now) is None
        lease = await session.scalar(select(HypermeshLease).where(HypermeshLease.device_id == device.id))
        assert lease is None


@pytest.mark.integration
@pytest.mark.asyncio
async def test_fleet_pause_target_completes_with_sell_pause_job(endpoint, migrated_postgres):
    client, maker, authorized = endpoint
    person = await account(maker)
    from test_fleet_management import device_for, headers, change

    device = await device_for(maker, person)
    authorized.add((person["tenant_id"], person["subject"], "hyperme.sh"))
    owner = headers(person, "controlplane-frontend")
    applied, _ = await change(
        client, "leaser", owner, {"device_ids": [str(device.id)]}, {"kind": "pause", "held": True},
    )
    request_id = applied["request_id"]
    target_row = applied["targets"][0]
    assert target_row["state"] == "queued"
    job_id = UUID(target_row["job_id"])
    now = datetime.now(UTC)
    async with transaction(person["tenant_id"]) as session, session.begin():
        job = await session.get(HypermeshJob, job_id)
        job.status = "passed"
        job.completed_at = now
    view = await client.get(f"/api/v1/hypermesh/fleet/leaser/actions/{request_id}", headers=owner)
    assert view.status_code == 200, view.text
    target = next(row for row in view.json()["targets"] if row["device_id"] == str(device.id))
    assert target["state"] == "completed"
    assert target["completed_at"] is not None


@pytest.mark.asyncio
async def test_gateway_control_shared_between_credentials(migrated_postgres):
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    tenant = uuid.uuid4()
    secret_a = f"hm_gw_{secrets.token_urlsafe(24)}"
    secret_b = f"hm_gw_{secrets.token_urlsafe(24)}"
    async with transaction(tenant) as session, session.begin():
        for gateway_id, secret in ((uuid.uuid4(), secret_a), (uuid.uuid4(), secret_b)):
            session.add(HypermeshGateway(
                id=gateway_id, tenant_id=tenant, name=gateway_id.hex[:8],
                secret_hash=hashlib.sha256(secret.encode()).hexdigest(),
                credential_prefix=secrets.token_urlsafe(6), created_at=datetime.now(UTC),
            ))
    app = FastAPI()
    app.state.hm_store = store
    app.include_router(gateway_control_router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://plane.test") as client:
        base = {"X-Tenant-ID": str(tenant)}
        wrote = await client.put(
            "/api/v1/hypermesh/gateway/control",
            headers=base | {"Authorization": f"Bearer {secret_a}"},
            json={"paused": True, "draining": False},
        )
        assert wrote.status_code == 200, wrote.text
        read = await client.get(
            "/api/v1/hypermesh/gateway/control",
            headers=base | {"Authorization": f"Bearer {secret_b}"},
        )
        assert read.json()["paused"] is True

