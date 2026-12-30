from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_HOST_ORG_ID
"""Supervisor hosts enroll and heartbeat, and stay out of offers."""


from payment_owner_fixture import settled_payment
import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from hypermesh_service.domain.models import (
    CertJob,
    HostType,
    JobKind,
    JobStatus,
    Lease,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    PathBState,
    SellState,
    offers_model_lease,
)
from hypermesh_service.host_certification import device_available_to_schedule
from hypermesh_service.leases import (
    LEASE_START_NOT_MODEL,
    _enqueue_lease_start,
    apply_payment_succeeded,
    list_public_nodes,
    list_renter_host_devices,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import agent_headers
from controlplane_events.payloads.payment_events import PaymentSucceededPayload


def _device_body(serial: str) -> dict:
    return {
        "class_id": "agx-large",
        "host_org_id": str(FYBER_HOST_ORG_ID),
        "serial": serial,
        "lab": False,
        "path_a": {
            "sku": "AGX Orin 64GB",
            "vendor": "NVIDIA",
            "module": "AGX Orin 64GB",
            "intake_result": "accepted",
            "identity": serial.lower(),
        },
    }


def _selling(device, *, host_type: HostType):
    return device.model_copy(
        update={
            "sell_state": SellState.SELLING,
            "loaded_catalog_id": CATALOG_LLAMA_8B,
            "loaded_instance_state": LoadedInstanceState.GREEN,
            "path_b_state": PathBState.GREEN,
            "enrolled": True,
            "last_heartbeat_at": datetime.now(UTC),
            "host_type": host_type,
        }
    )


def test_supervisor_is_excluded_from_offers_and_public_nodes():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    model = _selling(device, host_type=HostType.MODEL)
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = model
    assert [row.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID)] == [
        FYBER_AGX_DEVICE_ID
    ]
    assert device_available_to_schedule(model) is True
    assert len(list_public_nodes(store, MARKETPLACE_TENANT_ID)) == 1

    supervisor = _selling(device, host_type=HostType.SUPERVISOR)
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = supervisor
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID) == []
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B) == []
    assert device_available_to_schedule(supervisor) is False
    assert list_public_nodes(store, MARKETPLACE_TENANT_ID) == []


def test_host_type_survives_persist_bounce():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    device = first.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    first.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"host_type": HostType.SUPERVISOR}
    )
    restored = HypermeshStore(session)
    assert (
        restored.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID].host_type
        is HostType.SUPERVISOR
    )


@pytest.mark.asyncio
async def test_supervisor_enroll_stores_type_and_skips_cert(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json=_device_body("SUPERVISOR-HOST-01"),
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={
            "enroll_token": created.json()["issued_enroll_token"],
            "host_type": "supervisor",
        },
    )
    assert enrolled.status_code == 200, enrolled.text
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    row = next(item for item in listed.json() if item["id"] == device_id)
    assert row["host_type"] == "supervisor"
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=agent_headers(tenant_headers, enrolled.json()["device_secret"]),
        params={"device_id": device_id},
    )
    assert pulled.status_code == 204, pulled.text


@pytest.mark.asyncio
async def test_invalid_host_type_is_rejected(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json=_device_body("SUPERVISOR-HOST-02"),
    )
    assert created.status_code == 201, created.text
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={
            "enroll_token": created.json()["issued_enroll_token"],
            "host_type": "weight",
        },
    )
    assert enrolled.status_code == 422, enrolled.text


@pytest.mark.asyncio
async def test_heartbeat_health_sets_host_type_and_ignores_other_fields(
    http_client, tenant_headers
):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json=_device_body("SUPERVISOR-HOST-03"),
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": created.json()["issued_enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    row = next(item for item in listed.json() if item["id"] == device_id)
    assert row["host_type"] == "model"

    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, enrolled.json()["device_secret"]),
        json={
            "device_id": device_id,
            "uptime_s": 1,
            "health": {
                "host_type": "supervisor",
                "tunnel_state": "up",
                "build_commit": "abc",
                "last_sync_error_class": "",
                "last_sync_http_status": 0,
            },
        },
    )
    assert beat.status_code == 200, beat.text
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    row = next(item for item in listed.json() if item["id"] == device_id)
    assert row["host_type"] == "supervisor"

    again = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, enrolled.json()["device_secret"]),
        json={"device_id": device_id, "uptime_s": 2},
    )
    assert again.status_code == 200, again.text
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=tenant_headers)
    row = next(item for item in listed.json() if item["id"] == device_id)
    assert row["host_type"] == "supervisor"


def _lease(device, *, status: LeaseStatus) -> Lease:
    return Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=status,
        renter_user_id=uuid.uuid4(),
        class_id=device.class_id,
        catalog_id=CATALOG_LLAMA_8B,
        device_id=device.id,
        host_org_id=device.host_org_id,
        reserved_hours=1,
        billing_record_id=uuid.uuid4(),
        created_at=datetime.now(UTC),
    )


def _compact_cert_jobs(store, device_id: uuid.UUID):
    return [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.device_id == device_id and job.kind is JobKind.COMPACT_CERT
    ]


def test_missing_host_type_fails_closed_for_offers_and_lease_start():
    assert offers_model_lease(None) is False
    assert offers_model_lease("weight") is False
    assert offers_model_lease(HostType.SUPERVISOR) is False
    assert offers_model_lease(HostType.MODEL) is True

    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    selling = _selling(device, host_type=HostType.MODEL)
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = selling
    assert device_available_to_schedule(selling) is True

    closed = selling.model_copy(update={"host_type": None})
    store.devices_for(MARKETPLACE_TENANT_ID)[closed.id] = closed
    reloaded = store.devices_for(MARKETPLACE_TENANT_ID)[closed.id]
    assert reloaded.host_type is None
    assert device_available_to_schedule(reloaded) is False
    offered = {
        row.id
        for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID)
        + list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B)
    }
    assert FYBER_AGX_DEVICE_ID not in offered
    public_labels = [row.public_label for row in list_public_nodes(store, MARKETPLACE_TENANT_ID)]
    assert f"{selling.class_id} {str(FYBER_AGX_DEVICE_ID)[:8]}" not in public_labels
    lease = _lease(selling, status=LeaseStatus.PAID)
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    with pytest.raises(HTTPException) as missing:
        _enqueue_lease_start(store, lease)
    assert missing.value.status_code == 409
    assert missing.value.detail == LEASE_START_NOT_MODEL
    assert not any(
        job.kind is JobKind.LEASE_START
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
    )


def test_supervisor_refuses_lease_start():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    supervisor = _selling(device, host_type=HostType.SUPERVISOR)
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = supervisor
    lease = _lease(supervisor, status=LeaseStatus.PAID)
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    with pytest.raises(HTTPException) as refused:
        _enqueue_lease_start(store, lease)
    assert refused.value.status_code == 409
    assert refused.value.detail == LEASE_START_NOT_MODEL
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.PAID


@pytest.mark.asyncio
async def test_supervisor_payment_does_not_enqueue_lease_start():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    supervisor = _selling(device, host_type=HostType.SUPERVISOR)
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = supervisor
    offered = _lease(supervisor, status=LeaseStatus.OFFERED)
    store.leases_for(MARKETPLACE_TENANT_ID)[offered.id] = offered
    result = await apply_payment_succeeded(
        store,
        PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=offered.billing_record_id,
            amount_cents=1800,
        ),
    payment=settled_payment(offered),)
    assert result is not None
    assert result.status is LeaseStatus.PAID
    assert not any(
        job.kind is JobKind.LEASE_START
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
    )


def test_pending_compact_cert_hides_a_green_model_until_it_passes():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    selling = _selling(device, host_type=HostType.MODEL)
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = selling
    assert [row.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID)] == [
        FYBER_AGX_DEVICE_ID
    ]

    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        kind=JobKind.COMPACT_CERT,
        created_at=datetime.now(UTC),
    )
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id] = job
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID) == []
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B) == []

    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id] = job.model_copy(
        update={"status": JobStatus.PASSED}
    )
    assert [row.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID)] == [
        FYBER_AGX_DEVICE_ID
    ]
    assert [
        row.id
        for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B)
    ] == [FYBER_AGX_DEVICE_ID]


@pytest.mark.asyncio
@pytest.mark.production_seed
async def test_heartbeat_host_type_switch_updates_offers_and_cert(
    http_client, app, tenant_headers
):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json=_device_body("SUPERVISOR-HOST-04"),
    )
    assert created.status_code == 201, created.text
    device_id = uuid.UUID(created.json()["id"])
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={
            "enroll_token": created.json()["issued_enroll_token"],
            "host_type": "supervisor",
        },
    )
    assert enrolled.status_code == 200, enrolled.text
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[device_id]
    store.devices_for(MARKETPLACE_TENANT_ID)[device_id] = _selling(
        device, host_type=HostType.SUPERVISOR
    )
    assert _compact_cert_jobs(store, device_id) == []
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B) == []

    headers = agent_headers(tenant_headers, enrolled.json()["device_secret"])

    def beat(host_type: str | None):
        body: dict = {"device_id": str(device_id), "uptime_s": 1}
        if host_type is not None:
            body["health"] = {"host_type": host_type}
        return body

    to_model = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json=beat("model"),
    )
    assert to_model.status_code == 200, to_model.text
    assert (
        store.devices_for(MARKETPLACE_TENANT_ID)[device_id].host_type is HostType.MODEL
    )
    # Stored path_b is already green. Offers wait for the new compact-cert.
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID) == []
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B) == []
    jobs = _compact_cert_jobs(store, device_id)
    assert len(jobs) == 1
    assert jobs[0].status is JobStatus.PENDING

    again = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json=beat("model"),
    )
    assert again.status_code == 200, again.text
    assert len(_compact_cert_jobs(store, device_id)) == 1
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID) == []

    passed = jobs[0].model_copy(update={"status": JobStatus.PASSED})
    store.jobs_for(MARKETPLACE_TENANT_ID)[passed.id] = passed
    assert [row.id for row in list_renter_host_devices(store, MARKETPLACE_TENANT_ID)] == [
        device_id
    ]

    to_supervisor = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json=beat("supervisor"),
    )
    assert to_supervisor.status_code == 200, to_supervisor.text
    assert (
        store.devices_for(MARKETPLACE_TENANT_ID)[device_id].host_type
        is HostType.SUPERVISOR
    )
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID) == []
    assert (
        device_available_to_schedule(store.devices_for(MARKETPLACE_TENANT_ID)[device_id])
        is False
    )

    omitted = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json=beat(None),
    )
    assert omitted.status_code == 200, omitted.text
    assert (
        store.devices_for(MARKETPLACE_TENANT_ID)[device_id].host_type
        is HostType.SUPERVISOR
    )
    assert list_renter_host_devices(store, MARKETPLACE_TENANT_ID) == []
