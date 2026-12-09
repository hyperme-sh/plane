from __future__ import annotations
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID

import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.domain.models import JobStatus, Lease, LeaseKind, LeaseStatus
from hypermesh_service.events import (
    CERT_PATH_B_FAILED_V1,
    CERT_PATH_B_PASSED_V1,
    LEASE_STARTED_V1,
)
from hypermesh_service.leases import (
    _enqueue_lease_start,
    apply_job_result,
    stamp_catalog_from_lease_start,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import internal_settle_headers, agent_headers, enroll_seed_secret, DEFAULT_RENTER_SUB


HOST_OS = "sha256:host-os-telem"
MODEL = LLAMA_8B_HASH
OCI_PIN = "ghcr.io/hyperme-sh/llama-runtime:fixture"


@pytest.fixture(autouse=True)
def approved_runtime_repository(monkeypatch):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/hyperme-sh/llama-runtime"]')


def _pin_catalog(store, **updates):
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(update=updates)
    return catalog[CATALOG_LLAMA_8B]


def _starting_p2_lease(store) -> Lease:
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.STARTING,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


def test_empty_digest_does_not_stamp_catalog():
    session = MemoryPersistSession()
    store = new_seeded_store(session)
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    stamp_catalog_from_lease_start(store, MARKETPLACE_TENANT_ID, device, "")
    stamp_catalog_from_lease_start(store, MARKETPLACE_TENANT_ID, device, "   ")
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert row.certified is False
    assert row.file_hash == LLAMA_8B_HASH
    assert row.image_ref == SEEDED_LLAMA_RUNTIME


def test_lease_start_digest_stamps_llama_sku_and_survives_persist():
    session = MemoryPersistSession()
    store = new_seeded_store(session)
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=None)
    stamp_catalog_from_lease_start(
        store, MARKETPLACE_TENANT_ID, device, MODEL, catalog_id=CATALOG_LLAMA_8B
    )
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert row.certified is False
    assert row.file_hash == MODEL
    assert row.image_ref == OCI_PIN
    restored = HypermeshStore(session).catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert restored.certified is False
    assert restored.file_hash == MODEL
    assert restored.image_ref == OCI_PIN


def test_stamp_does_not_write_oci_into_file_hash_or_overwrite_image_ref():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=None)
    stamp_catalog_from_lease_start(
        store, MARKETPLACE_TENANT_ID, device, MODEL, catalog_id=CATALOG_LLAMA_8B
    )
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert row.file_hash == MODEL
    assert row.file_hash != OCI_PIN
    assert row.image_ref == OCI_PIN


def test_stamp_refuses_oci_ref_and_does_not_overwrite_existing_file_hash():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=MODEL, certified=True)
    stamp_catalog_from_lease_start(
        store,
        MARKETPLACE_TENANT_ID,
        device,
        OCI_PIN,
        catalog_id=CATALOG_LLAMA_8B,
        job_image_ref=OCI_PIN,
    )
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert row.file_hash == MODEL
    assert row.file_hash != OCI_PIN
    assert row.image_ref == OCI_PIN
    assert row.certified is True


def test_stamp_does_not_write_oci_when_file_hash_unset():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=None)
    stamp_catalog_from_lease_start(
        store,
        MARKETPLACE_TENANT_ID,
        device,
        OCI_PIN,
        catalog_id=CATALOG_LLAMA_8B,
        job_image_ref=OCI_PIN,
    )
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert row.file_hash is None
    assert row.file_hash != OCI_PIN
    assert row.image_ref == OCI_PIN
    assert row.certified is False


@pytest.mark.asyncio
async def test_lease_start_pass_with_oci_image_ref_does_not_mutate_file_hash():
    """Soft B: Host echoing job.image_ref must not overwrite GGUF file_hash."""

    store = new_seeded_store()
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=MODEL, certified=True)
    job = _enqueue_lease_start(store, _starting_p2_lease(store))
    assert job.image_ref == OCI_PIN
    updated = await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job,
        passed=True,
        image_hash=OCI_PIN,
    )
    assert updated.status is JobStatus.FAILED
    assert updated.image_hash == OCI_PIN
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert row.file_hash == MODEL
    assert row.file_hash != OCI_PIN
    assert row.image_ref == OCI_PIN
    assert row.certified is True


def test_enqueue_lease_start_uses_catalog_image_ref_not_file_hash():
    store = new_seeded_store()
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=MODEL, certified=True)
    job = _enqueue_lease_start(store, _starting_p2_lease(store))
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert job.image_ref == OCI_PIN
    assert job.image_ref != MODEL
    assert row.file_hash == MODEL
    assert row.image_ref == OCI_PIN


def test_enqueue_lease_start_empty_when_image_ref_unset_even_if_file_hash():
    store = new_seeded_store()
    _pin_catalog(store, file_hash=MODEL, certified=True, image_ref=None)
    job = _enqueue_lease_start(store, _starting_p2_lease(store))
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert job.image_ref == ""
    assert row.file_hash == MODEL
    assert row.image_ref is None


@pytest.mark.asyncio
async def test_path_b_pass_with_host_hash_goes_green_without_stamping_catalog(
    http_client, tenant_headers, event_sink
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    assert job.status_code == 201, job.text
    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": HOST_OS},
    )
    assert result.status_code == 200, result.text
    assert result.json()["status"] == "passed"
    assert CERT_PATH_B_PASSED_V1 in [e["event_type"] for e in event_sink]

    devices = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    seed = next(d for d in devices.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert seed["path_b_state"] == "green"
    assert seed["last_image_hash"] == HOST_OS

    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    assert catalog.status_code == 200
    row = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    assert row["certified"] is False
    assert row["file_hash"] == LLAMA_8B_HASH
    assert row["image_ref"] == SEEDED_LLAMA_RUNTIME

    chat = await http_client.post(
        "/api/v1/hypermesh/renter/chat/completions",
        headers=tenant_headers,
        json={
            "lease_id": str(uuid.uuid4()),
            "model": CATALOG_LLAMA_8B,
            "messages": [{"role": "user", "content": "secret prompt must not be evented"}],
        },
    )
    assert chat.status_code == 409
    assert chat.json()["detail"] == "instance not ready"
    dumped = str(event_sink)
    assert "secret prompt" not in dumped
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_path_b_pass_without_digest_does_not_stamp_or_activate(
    http_client, tenant_headers, event_sink
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": True},
    )
    assert result.status_code == 200
    assert result.json()["status"] == "failed"
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    row = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    assert row["certified"] is False
    assert row["file_hash"] == LLAMA_8B_HASH
    types = [e["event_type"] for e in event_sink]
    assert CERT_PATH_B_PASSED_V1 not in types
    assert CERT_PATH_B_FAILED_V1 not in types
    assert LEASE_STARTED_V1 not in types
    devices = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    seed = next(d for d in devices.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert seed["path_b_state"] == "green"
    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway"},
    )
    assert issued.status_code == 201, issued.text
    gateway_headers = agent_headers(tenant_headers, issued.json()["service_secret"])
    tickets = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert tickets.status_code == 200, tickets.text
    assert tickets.json()["tickets"] == []


@pytest.mark.asyncio
async def test_path_b_pass_with_whitespace_hash_does_not_go_green_or_stamp(
    http_client, tenant_headers, event_sink
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": "   "},
    )
    assert result.status_code == 200
    assert result.json()["status"] == "failed"
    assert result.json().get("image_hash") is None
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    row = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    assert row["certified"] is False
    assert row["file_hash"] == LLAMA_8B_HASH
    types = [e["event_type"] for e in event_sink]
    assert CERT_PATH_B_PASSED_V1 not in types
    assert CERT_PATH_B_FAILED_V1 not in types


@pytest.mark.asyncio
async def test_heartbeat_loaded_model_hash_does_not_stamp_catalog(
    http_client, tenant_headers, event_sink
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "image_hash": "sha256:heartbeat-image-not-cert",
            "loaded_model_hash": "sha256:telemetry-only-not-cert",
            "uptime_s": 12,
        },
    )
    assert beat.status_code == 200
    devices = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    seed = next(d for d in devices.json() if d["id"] == str(FYBER_AGX_DEVICE_ID))
    assert seed["last_loaded_model_hash"] == "sha256:telemetry-only-not-cert"
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    row = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    assert row["certified"] is False
    assert row["file_hash"] == LLAMA_8B_HASH
    assert CERT_PATH_B_PASSED_V1 not in [e["event_type"] for e in event_sink]


async def _offer_and_pay_p2(http_client, tenant_headers):
    renter = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 1800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    return lease


@pytest.mark.asyncio
async def test_lease_start_job_body_digest_cannot_replace_result_image_hash(
    http_client, tenant_headers, event_sink
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    path_b = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{path_b.json()['id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": HOST_OS},
    )
    lease = await _offer_and_pay_p2(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    assert start_job["kind"] == "lease_start"
    assert start_job["image_ref"] == SEEDED_LLAMA_RUNTIME
    bare = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True},
    )
    assert bare.status_code == 200
    assert bare.json()["status"] == "failed"
    assert not (bare.json().get("image_hash") or "").strip()
    await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "starting"
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    row = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    assert row["certified"] is True
    assert row["tokens_per_sec"] == 1
    assert row["file_hash"] == LLAMA_8B_HASH
    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway"},
    )
    gateway_headers = agent_headers(tenant_headers, issued.json()["service_secret"])
    tickets = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers=gateway_headers,
    )
    assert tickets.json()["tickets"] == []


@pytest.mark.asyncio
async def test_lease_start_model_digest_stamps_catalog_not_host_os_hash(
    http_client, tenant_headers, event_sink
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    path_b = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{path_b.json()['id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": HOST_OS},
    )
    lease = await _offer_and_pay_p2(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    assert start_job["kind"] == "lease_start"
    assert start_job["image_ref"] == SEEDED_LLAMA_RUNTIME
    soaked = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": MODEL},
    )
    assert soaked.status_code == 200
    assert soaked.json()["status"] == "passed"
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    row = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    assert row["certified"] is True
    assert row["tokens_per_sec"] == 1
    assert row["file_hash"] == MODEL
    assert row["file_hash"] != HOST_OS
    assert row["image_ref"] == SEEDED_LLAMA_RUNTIME
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "starting"
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]
    await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    active = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert active.json()["status"] == "active"
    assert LEASE_STARTED_V1 in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_paid_lease_start_job_body_uses_catalog_image_ref(
    http_client, tenant_headers, app
):
    store = app.state.hm_store
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(
        update={"image_ref": OCI_PIN, "file_hash": MODEL, "certified": True}
    )
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _offer_and_pay_p2(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    assert start_job["kind"] == "lease_start"
    assert start_job["image_ref"] == OCI_PIN
    assert start_job["image_ref"] != MODEL
    public = await http_client.get("/api/v1/hypermesh/catalog")
    listed = next(item for item in public.json() if item["id"] == CATALOG_LLAMA_8B)
    assert listed["image_ref"] == OCI_PIN
    assert listed["file_hash"] == MODEL


@pytest.mark.asyncio
async def test_lease_start_result_echoing_oci_image_ref_does_not_mutate_file_hash(
    http_client, tenant_headers, app
):
    """Host certification: lease_start pass with OCI image_ref must not write it to file_hash."""

    store = app.state.hm_store
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(
        update={"image_ref": OCI_PIN, "file_hash": MODEL, "certified": True}
    )
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    await _offer_and_pay_p2(http_client, tenant_headers)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    assert start_job["kind"] == "lease_start"
    assert start_job["image_ref"] == OCI_PIN
    soaked = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": OCI_PIN},
    )
    assert soaked.status_code == 200, soaked.text
    assert soaked.json()["status"] == "failed"
    public = await http_client.get("/api/v1/hypermesh/catalog")
    listed = next(item for item in public.json() if item["id"] == CATALOG_LLAMA_8B)
    assert listed["file_hash"] == MODEL
    assert listed["file_hash"] != OCI_PIN
    assert listed["image_ref"] == OCI_PIN
    assert listed["certified"] is True

@pytest.mark.asyncio
async def test_mismatched_lease_result_cannot_replace_verified_pin_or_activate():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    wrong = "sha256:" + "f" * 64
    stamp_catalog_from_lease_start(store, MARKETPLACE_TENANT_ID, device, wrong)
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].file_hash == LLAMA_8B_HASH
    lease = _starting_p2_lease(store)
    job = _enqueue_lease_start(store, lease)
    result = await apply_job_result(store, MARKETPLACE_TENANT_ID, job, passed=True, image_hash=wrong)
    assert result.status is JobStatus.FAILED
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.FAILED
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].file_hash == LLAMA_8B_HASH
