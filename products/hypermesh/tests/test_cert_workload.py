from __future__ import annotations

import uuid
from datetime import UTC, datetime

import pytest

from conftest import agent_headers, enroll_seed_secret
from host_fixture import FYBER_AGX_DEVICE_ID
from hypermesh_service.cert_workload import agent_workload
from hypermesh_service.domain.models import CertJob, JobKind
from hypermesh_service.seed import CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID
from hypermesh_service.store import new_seeded_store

PIN = "example.invalid/runtime:test"
HASH = "sha256:" + "b" * 64


@pytest.fixture(autouse=True)
def approved_runtime_repository(monkeypatch):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["example.invalid/runtime","example.invalid/assigned"]')


def fixture():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    catalog[CATALOG_LLAMA_8B] = catalog[CATALOG_LLAMA_8B].model_copy(update={
        "file_hash": HASH, "image_ref": PIN, "runtime": "nvidia",
        "size_bytes": 4920739232, "advertised_context": 16384,
    })
    job = CertJob(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID,
                  device_id=device.id, kind=JobKind.COMPACT_CERT,
                  catalog_id=CATALOG_LLAMA_8B, suite_id="pack-v1",
                  created_at=datetime.now(UTC))
    return store, device, job


def test_dispatch_adds_separate_model_and_runtime_pins(monkeypatch):
    store, device, job = fixture()
    refreshed = []
    monkeypatch.setattr(type(store), "reload_host_eligibility",
                        lambda self, tenant, **kw: refreshed.append((tenant, kw)))
    payload = agent_workload(store, device, job)
    assert payload.image_ref == PIN
    assert payload.file_hash == HASH
    assert payload.runtime == "nvidia"
    assert payload.backend == "cuda-jetson"
    assert payload.size_bytes == 4920739232
    assert payload.certification_context_tokens == 16384
    assert refreshed == [(MARKETPLACE_TENANT_ID, {"tables": ("catalog",)})]
    assert job.image_ref is None  # dispatch projection does not mutate the stored job


def test_assigned_runtime_pin_wins():
    store, device, job = fixture()
    assigned = "example.invalid/assigned:test"
    job = job.model_copy(update={"image_ref": assigned, "runtime": "explicit"})
    payload = agent_workload(store, device, job)
    assert payload.image_ref == assigned
    assert payload.runtime == "explicit"


@pytest.mark.parametrize("missing", ["catalog", "hash", "image", "class"])
def test_missing_or_wrong_class_catalog_does_not_invent_pins(missing):
    store, device, job = fixture()
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    if missing == "catalog":
        del catalog[CATALOG_LLAMA_8B]
    else:
        key = {"hash": "file_hash", "image": "image_ref", "class": "class_id"}[missing]
        catalog[CATALOG_LLAMA_8B] = row.model_copy(update={key: "other" if missing == "class" else None})
    payload = agent_workload(store, device, job)
    if missing == "image":
        assert payload.image_ref is None
    else:
        assert payload.file_hash is None


def test_lab_pull_content_digest_and_unscoped_telemetry_are_preserved():
    store, device, job = fixture()
    pin = "sha256:" + "c" * 64
    pull = job.model_copy(update={"kind": JobKind.LAB_PULL, "file_hash": pin})
    payload = agent_workload(store, device, pull)
    assert pull.image_ref is None
    assert payload.image_ref is None
    assert payload.file_hash == pin
    assert payload.certification_context_tokens is None
    assert payload.size_bytes == 4920739232
    telemetry = job.model_copy(update={"kind": JobKind.PATH_B, "catalog_id": None})
    assert agent_workload(store, device, telemetry) == telemetry.to_agent_job()


@pytest.mark.asyncio
async def test_authenticated_pull_exposes_pins(http_client, tenant_headers, app):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    store = app.state.hm_store
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    catalog[CATALOG_LLAMA_8B] = catalog[CATALOG_LLAMA_8B].model_copy(update={
        "file_hash": HASH, "image_ref": PIN, "runtime": "nvidia",
    })
    jobs = store.jobs_for(MARKETPLACE_TENANT_ID)
    for existing in list(jobs.values()):
        del jobs[existing.id]
    job = CertJob(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID,
                  device_id=FYBER_AGX_DEVICE_ID, kind=JobKind.COMPACT_CERT,
                  catalog_id=CATALOG_LLAMA_8B, suite_id="pack-v1",
                  created_at=datetime.now(UTC))
    jobs[job.id] = job
    response = await http_client.get("/api/v1/hypermesh/agent/jobs",
        headers=agent_headers(tenant_headers, secret),
        params={"device_id": str(FYBER_AGX_DEVICE_ID)})
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["file_hash"] == HASH
    assert payload["image_ref"] == PIN
    assert payload["backend"] == "cuda-jetson"
    assert payload["certification_context_tokens"] == catalog[CATALOG_LLAMA_8B].advertised_context
    denied = await http_client.get("/api/v1/hypermesh/agent/jobs",
        headers=agent_headers(tenant_headers, "hm_dev_invalid"),
        params={"device_id": str(FYBER_AGX_DEVICE_ID)})
    assert denied.status_code == 401


def test_lease_download_pins_survive_catalog_change_and_persistence():
    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from hypermesh_service.leases import _enqueue_lease_start
    from hypermesh_service.persist import _sql_row, dump_for_persist
    store, device, _ = fixture()
    device = device.model_copy(update={"last_heartbeat_at": datetime.now(UTC)})
    store.devices_for(device.tenant_id)[device.id] = device
    lease = Lease(id=uuid.uuid4(), tenant_id=device.tenant_id, device_id=device.id,
        kind=LeaseKind.P2_LOADED_MODEL, status=LeaseStatus.PAID, renter_user_id=uuid.uuid4(),
        class_id=device.class_id, catalog_id=CATALOG_LLAMA_8B, reserved_hours=1, created_at=datetime.now(UTC))
    store.leases_for(device.tenant_id)[lease.id] = lease
    job = _enqueue_lease_start(store, lease)
    before = job.to_agent_job()
    assert before.file_hash == HASH and before.size_bytes == 4920739232
    row = _sql_row("jobs", dump_for_persist(job))
    assert row["file_hash"] == HASH and row["size_bytes"] == before.size_bytes
    catalog = store.catalog_for(device.tenant_id)
    catalog[CATALOG_LLAMA_8B] = catalog[CATALOG_LLAMA_8B].model_copy(update={"file_hash":"sha256:"+"c"*64,"size_bytes":123})
    assert agent_workload(store, device, job) == before
