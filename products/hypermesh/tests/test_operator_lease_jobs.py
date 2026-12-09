from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Operator POST /jobs lease_stop and remint lease_start. Same agent-jobs channel."""


import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.domain.models import (
    JobKind,
    JobStatus,
    LEASE_START_RUNTIME,
    Lease,
    LeaseKind,
    LeaseStatus,
)
from hypermesh_service.events import (
    LEASE_ENDED_V1,
    LEASE_FAILED_V1,
    LEASE_STARTED_V1,
)
from hypermesh_service.leases import _enqueue_lease_start, enqueue_lease_stop
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store
from conftest import agent_headers, enroll_seed_secret

OCI_PIN = SEEDED_LLAMA_RUNTIME
MODEL = "sha256:soak-llama-8b-q4"


def _live_lease(store, *, catalog_id: str | None = CATALOG_LLAMA_8B) -> Lease:
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id=catalog_id,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


def _pin_catalog(store, **updates):
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(update=updates)
    return catalog[CATALOG_LLAMA_8B]


def test_enqueue_lease_start_remint_reuses_pending_and_recreates_after_complete():
    store = new_seeded_store()
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=MODEL)
    lease = _live_lease(store)
    first = _enqueue_lease_start(store, lease)
    again = _enqueue_lease_start(store, lease)
    assert first.id == again.id
    assert first.kind is JobKind.LEASE_START
    assert first.lease_id == lease.id
    assert first.catalog_id == CATALOG_LLAMA_8B
    assert first.image_ref == OCI_PIN
    assert first.runtime == LEASE_START_RUNTIME

    store.jobs_for(MARKETPLACE_TENANT_ID)[first.id] = first.model_copy(
        update={"status": JobStatus.PASSED, "completed_at": datetime.now(UTC)}
    )
    remint = _enqueue_lease_start(store, lease)
    assert remint.id != first.id
    assert remint.status is JobStatus.PENDING
    assert remint.lease_id == lease.id
    assert remint.catalog_id == CATALOG_LLAMA_8B
    assert remint.image_ref == OCI_PIN
    pulled = store.next_pending_job(MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID)
    assert pulled is not None
    assert pulled.id == remint.id


def test_enqueue_lease_start_empty_digest_stays_empty():
    store = new_seeded_store()
    _pin_catalog(store, file_hash=MODEL, certified=True, image_ref=None)
    lease = _live_lease(store)
    job = _enqueue_lease_start(store, lease)
    assert job.image_ref == ""
    assert job.catalog_id == CATALOG_LLAMA_8B


@pytest.mark.asyncio
async def test_operator_lease_stop_enqueued_for_host_pull(
    http_client, tenant_headers, app, event_sink
):
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    # Operator JWT path does not require Device.site_id. site/jobs stays bind-scoped.
    assert not device.site_id
    lease = _live_lease(store)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    before = [e["event_type"] for e in event_sink]

    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "kind": "lease_stop",
            "lease_id": str(lease.id),
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["kind"] == "lease_stop"
    assert body["lease_id"] == str(lease.id)
    assert body["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert body["status"] == JobStatus.PENDING
    assert [e["event_type"] for e in event_sink] == before

    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200
    agent = pulled.json()
    assert agent["job_id"] == body["id"]
    assert agent["kind"] == "lease_stop"
    assert agent["lease_id"] == str(lease.id)
    assert LEASE_ENDED_V1 not in [e["event_type"] for e in event_sink]
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]
    assert LEASE_FAILED_V1 not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_operator_remint_lease_start_carries_catalog_pins(
    http_client, tenant_headers, app, event_sink
):
    store = app.state.hm_store
    _pin_catalog(store, image_ref=OCI_PIN, file_hash=MODEL, certified=True)
    lease = _live_lease(store)
    prior = enqueue_lease_stop(store, lease)
    assert prior is not None
    store.jobs_for(MARKETPLACE_TENANT_ID)[prior.id] = prior.model_copy(
        update={"status": JobStatus.PASSED, "completed_at": datetime.now(UTC)}
    )
    first_start = _enqueue_lease_start(store, lease)
    store.jobs_for(MARKETPLACE_TENANT_ID)[first_start.id] = first_start.model_copy(
        update={"status": JobStatus.PASSED, "completed_at": datetime.now(UTC)}
    )

    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    before = [e["event_type"] for e in event_sink]
    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "kind": "lease_start",
            "lease_id": str(lease.id),
        },
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["kind"] == "lease_start"
    assert body["lease_id"] == str(lease.id)
    assert body["catalog_id"] == CATALOG_LLAMA_8B
    assert body["image_ref"] == OCI_PIN
    assert body["runtime"] == LEASE_START_RUNTIME
    assert body["id"] != str(first_start.id)
    assert [e["event_type"] for e in event_sink] == before

    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200
    agent = pulled.json()
    assert agent["job_id"] == body["id"]
    assert agent["kind"] == "lease_start"
    assert agent["lease_id"] == str(lease.id)
    assert agent["catalog_id"] == CATALOG_LLAMA_8B
    assert agent["image_ref"] == OCI_PIN
    assert agent["runtime"] == LEASE_START_RUNTIME
    types = [e["event_type"] for e in event_sink]
    assert LEASE_STARTED_V1 not in types
    assert "hypermesh.lease.remint" not in types
    assert not any("remint" in e["event_type"] for e in event_sink)


@pytest.mark.asyncio
async def test_operator_lease_jobs_404_unknown_lease(http_client, tenant_headers):
    missing_stop = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "kind": "lease_stop",
            "lease_id": str(uuid.uuid4()),
        },
    )
    assert missing_stop.status_code == 404
    assert missing_stop.json()["detail"] == "Lease not found"

    missing_start = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "kind": "lease_start",
            "lease_id": str(uuid.uuid4()),
        },
    )
    assert missing_start.status_code == 404
    assert missing_start.json()["detail"] == "Lease not found"


@pytest.mark.asyncio
async def test_operator_lease_jobs_422_missing_lease_id(http_client, tenant_headers, app):
    lease = _live_lease(app.state.hm_store)
    for kind in ("lease_stop", "lease_start"):
        omitted = await http_client.post(
            "/api/v1/hypermesh/jobs",
            headers=tenant_headers,
            json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": kind},
        )
        assert omitted.status_code == 422, kind
        assert f"{kind} requires lease_id" in str(omitted.json())

        empty = await http_client.post(
            "/api/v1/hypermesh/jobs",
            headers=tenant_headers,
            json={
                "device_id": str(FYBER_AGX_DEVICE_ID),
                "kind": kind,
                "lease_id": "",
            },
        )
        assert empty.status_code == 422, kind
        assert f"{kind} requires lease_id" in str(empty.json())

    mismatch = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "kind": "lease_stop",
            "lease_id": str(lease.id),
        },
    )
    assert mismatch.status_code == 201


@pytest.mark.asyncio
async def test_operator_lease_job_openapi_and_site_jobs_unchanged(http_client):
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    body = spec.json()
    job_create = body["components"]["schemas"]["JobCreate"]
    assert "lease_id" in job_create["properties"]
    site = body["components"]["schemas"]["SiteJobCreate"]
    kind = site["properties"]["kind"]
    blob = str(kind)
    assert "lease_stop" in blob
    assert "sell_pause" in blob
    assert "lease_start" not in blob
    assert "path_b" not in blob
    assert "/api/v1/hypermesh/site/jobs" in body["paths"]
    assert "/api/v1/hypermesh/jobs" in body["paths"]
