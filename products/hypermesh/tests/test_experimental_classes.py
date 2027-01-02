"""Experimental enrollment cannot grant marketplace or certification authority."""
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from conftest import ensure_production_gateway_env, tenant_session_headers
from hypermesh_service.domain.models import Device, PathAAttest
from hypermesh_service.experimental_classes import DARWIN_LAB_CLASS_ID
from hypermesh_service.host_certification import enqueue_compact_cert_job, enqueue_lab_envelope_job
from hypermesh_service.leases import enqueue_sell_resume
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store


@pytest.mark.production_seed
@pytest.mark.parametrize("environment", [None, "production", "staging", "test"])
@pytest.mark.parametrize("tier", [None, "", "production", "staging", "unknown", "test", " TEST "])
def test_experimental_seed_is_test_only(monkeypatch, environment, tier):
    monkeypatch.delenv("HYPERMESH_DEPLOYMENT_TIER", raising=False)
    if tier is not None:
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
    monkeypatch.delenv("FASTAPI_ENV", raising=False)
    if environment is not None:
        monkeypatch.setenv("FASTAPI_ENV", environment)
    if tier is not None and tier.strip().lower() == "production":
        ensure_production_gateway_env(monkeypatch)
    store = new_seeded_store()
    row = store.classes_for(MARKETPLACE_TENANT_ID).get(DARWIN_LAB_CLASS_ID)
    assert (row is not None) is ((tier.strip().lower() if tier is not None else environment) == "test")
    if row:
        assert not row.public_sku
        assert row.memory_gb == 0  # unspecified, not a fabricated Mac capacity
        assert row.hourly_rate_cents == 0
        assert row.tokens_per_sec is None
        assert not row.path_b_suite_id
        assert not any(c.class_id == row.id for c in store.catalog_for(MARKETPLACE_TENANT_ID).values())


@pytest.mark.production_seed
@pytest.mark.parametrize("runtime,tier", [("test", None), ("production", "test")])
def test_experimental_seed_survives_restart_without_inventory(monkeypatch, runtime, tier):
    from hypermesh_service.persist import MemoryPersistSession
    monkeypatch.setenv("FASTAPI_ENV", runtime)
    monkeypatch.delenv("HYPERMESH_DEPLOYMENT_TIER", raising=False)
    if tier is not None:
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
    persist = MemoryPersistSession()
    first = new_seeded_store(persist).classes_for(MARKETPLACE_TENANT_ID)[DARWIN_LAB_CLASS_ID]
    restarted = new_seeded_store(persist)
    assert restarted.classes_for(MARKETPLACE_TENANT_ID)[DARWIN_LAB_CLASS_ID] == first
    assert not restarted.devices_for(MARKETPLACE_TENANT_ID)


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime,tier", [("test", None), ("production", "test")])
async def test_authenticated_registration_choices_and_token_admission(
    http_client, app, tenant_a, host_grants, monkeypatch, runtime, tier,
):
    from hypermesh_service.seed import seed_marketplace
    monkeypatch.setenv("FASTAPI_ENV", runtime)
    monkeypatch.delenv("HYPERMESH_DEPLOYMENT_TIER", raising=False)
    if tier is not None:
        monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", tier)
    store = app.state.hm_store
    seed_marketplace(store)
    sub = str(uuid.uuid4())
    host_grants[sub] = uuid.uuid4()
    headers = tenant_session_headers(tenant_a, sub=sub, extra_roles=["host"])
    path = "/api/v1/hypermesh/host-org/classes"
    assert (await http_client.get(path, headers={"X-Tenant-ID": str(tenant_a)})).status_code == 401
    renter = tenant_session_headers(tenant_a, sub=str(uuid.uuid4()), extra_roles=["renter"])
    assert (await http_client.get(path, headers=renter)).status_code == 403
    choices = await http_client.get(path, headers=headers)
    assert choices.status_code == 200
    assert DARWIN_LAB_CLASS_ID in {c["id"] for c in choices.json()}
    public = await http_client.get("/api/v1/hypermesh/classes")
    assert DARWIN_LAB_CLASS_ID not in {c["id"] for c in public.json()}
    body = {"class_id": DARWIN_LAB_CLASS_ID, "serial": "macmini-lab",
            "path_a": {"sku": "Mac", "vendor": "Apple", "module": "M4",
                       "intake_result": "accepted", "identity": "macmini-lab"}}
    created = await http_client.post("/api/v1/hypermesh/devices", headers=headers, json=body)
    assert created.status_code == 201, created.text
    row = created.json()
    assert row["issued_enroll_token"]
    assert row["path_a"]["intake_result"] == "pending"
    assert row["path_b_state"] == "uncertified"
    assert row["sell_state"] == "n/a"
    assert not row["enrolled"]
    # Experimental model hosts still enroll and heartbeat, but never auto-certify.
    enrolled = await http_client.post("/api/v1/hypermesh/agent/enroll", headers={"X-Tenant-ID": str(tenant_a)},
        json={"enroll_token": row["issued_enroll_token"], "host_type": "model"})
    assert enrolled.status_code == 200, enrolled.text
    secret = enrolled.json()["device_secret"]
    heartbeat = await http_client.post("/api/v1/hypermesh/agent/heartbeat",
        headers={"X-Tenant-ID": str(tenant_a), "Authorization": f"Bearer {secret}"},
        json={"device_id": row["id"], "sell_state": "selling",
              "environment_hash": "sha256:" + "a" * 64})
    assert heartbeat.status_code == 200, heartbeat.text
    assert heartbeat.json()["sell_state"] == "selling"
    assert not any(j.device_id == uuid.UUID(row["id"]) for j in store.jobs_for(tenant_a).values())
    # A retained database row must not reopen test-only admission in production.
    monkeypatch.setenv("FASTAPI_ENV", "production")
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    choices = await http_client.get(path, headers=headers)
    assert DARWIN_LAB_CLASS_ID not in {c["id"] for c in choices.json()}
    body["serial"] = "another-mac"
    denied = await http_client.post("/api/v1/hypermesh/devices", headers=headers, json=body)
    assert denied.status_code == 409


@pytest.mark.production_seed
def test_experimental_identity_cannot_enqueue_certification_or_resume():
    store = new_seeded_store()
    device = Device(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID,
        class_id=DARWIN_LAB_CLASS_ID, host_org_id=uuid.uuid4(), serial="mac-lab",
        lab=True, created_at=datetime.now(UTC),
        path_a=PathAAttest(sku="Mac", vendor="Apple", module="M4", identity="lab"))
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device
    for enqueue in (enqueue_compact_cert_job, enqueue_lab_envelope_job):
        with pytest.raises(HTTPException) as error:
            enqueue(store, tenant_id=MARKETPLACE_TENANT_ID, device=device)
        assert error.value.status_code == 409
    with pytest.raises(HTTPException) as error:
        enqueue_sell_resume(store, tenant_id=MARKETPLACE_TENANT_ID, device_id=device.id)
    assert error.value.status_code == 409
    assert not store.jobs_for(MARKETPLACE_TENANT_ID)
