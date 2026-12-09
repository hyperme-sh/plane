from __future__ import annotations
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID
"""Open pin E: lease_start success writes loaded_* so _device_matches_p2 can pass."""


import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException

from hypermesh_service.domain.models import (
    JobStatus,
    Lease,
    LeaseCreate,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    P2_NOTHING_CERTIFIED,
    PathBState,
)
from hypermesh_service.leases import (
    _enqueue_lease_start,
    apply_job_result,
    enqueue_lease_stop,
    pick_device,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import internal_settle_headers, agent_headers, enroll_seed_secret, DEFAULT_RENTER_SUB


MODEL = LLAMA_8B_HASH


def _p2_create() -> LeaseCreate:
    return LeaseCreate(request_id=uuid.uuid4(),
        kind=LeaseKind.P2_LOADED_MODEL,
        catalog_id=CATALOG_LLAMA_8B,
        renter_user_id=uuid.uuid4(),
    )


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
        contract_id=uuid.uuid4(),
        contract_until=datetime.now(UTC) + timedelta(hours=1),
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


def _remint_null_loaded(store) -> None:
    """Simulate remint: path_b/enrolled stay; loaded_* drop to none/null."""

    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "loaded_catalog_id": None,
            "loaded_instance_state": LoadedInstanceState.NONE,
        }
    )
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    row = catalog[CATALOG_LLAMA_8B]
    catalog[CATALOG_LLAMA_8B] = row.model_copy(update={"certified": True, "file_hash": MODEL})


def _assert_loaded_green(device) -> None:
    assert device.loaded_catalog_id == CATALOG_LLAMA_8B
    assert device.loaded_instance_state is LoadedInstanceState.GREEN
    assert device.path_b_state is PathBState.GREEN
    assert device.enrolled is True


@pytest.mark.asyncio
async def test_lease_start_success_writes_loaded_so_p2_match_passes():
    store = new_seeded_store()
    _remint_null_loaded(store)
    with pytest.raises(HTTPException) as exc:
        pick_device(store, MARKETPLACE_TENANT_ID, _p2_create())
    assert exc.value.status_code == 409
    assert exc.value.detail == P2_NOTHING_CERTIFIED

    job = _enqueue_lease_start(store, _starting_p2_lease(store))
    updated = await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job,
        passed=True,
        image_hash=MODEL,
    )
    assert updated.status is JobStatus.PASSED
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    _assert_loaded_green(device)
    picked = pick_device(store, MARKETPLACE_TENANT_ID, _p2_create())
    assert picked.id == FYBER_AGX_DEVICE_ID
    assert picked.loaded_catalog_id == CATALOG_LLAMA_8B
    assert picked.loaded_instance_state is LoadedInstanceState.GREEN


@pytest.mark.asyncio
async def test_lease_start_empty_hash_does_not_write_loaded():
    store = new_seeded_store()
    _remint_null_loaded(store)
    job = _enqueue_lease_start(store, _starting_p2_lease(store))
    updated = await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job,
        passed=True,
        image_hash="",
    )
    assert updated.status is JobStatus.FAILED
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert device.loaded_catalog_id is None
    assert device.loaded_instance_state is LoadedInstanceState.NONE
    assert device.path_b_state is PathBState.GREEN
    assert device.enrolled is True
    with pytest.raises(HTTPException) as exc:
        pick_device(store, MARKETPLACE_TENANT_ID, _p2_create())
    assert exc.value.status_code == 409
    assert exc.value.detail == P2_NOTHING_CERTIFIED


@pytest.mark.asyncio
async def test_lease_start_fail_does_not_write_loaded():
    store = new_seeded_store()
    _remint_null_loaded(store)
    job = _enqueue_lease_start(store, _starting_p2_lease(store))
    updated = await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job,
        passed=False,
        image_hash=MODEL,
    )
    assert updated.status is JobStatus.FAILED
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert device.loaded_catalog_id is None
    assert device.loaded_instance_state is LoadedInstanceState.NONE
    with pytest.raises(HTTPException) as exc:
        pick_device(store, MARKETPLACE_TENANT_ID, _p2_create())
    assert exc.value.detail == P2_NOTHING_CERTIFIED


@pytest.mark.asyncio
async def test_lease_start_loaded_survives_persist():
    session = MemoryPersistSession()
    store = new_seeded_store(session)
    _remint_null_loaded(store)
    job = _enqueue_lease_start(store, _starting_p2_lease(store))
    await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job,
        passed=True,
        image_hash=MODEL,
    )
    restored = HypermeshStore(session).devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    _assert_loaded_green(restored)
    picked = pick_device(HypermeshStore(session), MARKETPLACE_TENANT_ID, _p2_create())
    assert picked.loaded_catalog_id == CATALOG_LLAMA_8B


@pytest.mark.asyncio
async def test_lease_stop_does_not_clear_loaded():
    """Open pin: clean stop — loaded_* stays so the next P2 create-lease can match."""

    store = new_seeded_store()
    _remint_null_loaded(store)
    lease = _starting_p2_lease(store)
    start = _enqueue_lease_start(store, lease)
    await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        start,
        passed=True,
        image_hash=MODEL,
    )
    stop = enqueue_lease_stop(store, lease)
    assert stop is not None
    await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        stop,
        passed=True,
        image_hash=None,
    )
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    _assert_loaded_green(device)
    ended = store.leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert ended.status is LeaseStatus.ENDED
    picked = pick_device(store, MARKETPLACE_TENANT_ID, _p2_create())
    assert picked.id == FYBER_AGX_DEVICE_ID


async def _offer_and_pay_p2(http_client, tenant_headers) -> dict:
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
    paid = await http_client.post(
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
    assert paid.status_code == 200, paid.text
    return paid.json()


@pytest.mark.asyncio
async def test_http_lease_start_writes_loaded_after_remint_null(
    http_client, tenant_headers, app
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    lease = await _offer_and_pay_p2(http_client, tenant_headers)

    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    path_b = device.path_b_state
    enrolled = device.enrolled
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "loaded_catalog_id": None,
            "loaded_instance_state": LoadedInstanceState.NONE,
        }
    )

    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    assert start_job["kind"] == "lease_start"
    soaked = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": MODEL},
    )
    assert soaked.status_code == 200, soaked.text
    assert soaked.json()["status"] == "passed"

    shown = await http_client.get(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}",
        headers=tenant_headers,
    )
    assert shown.status_code == 200, shown.text
    body = shown.json()
    assert body["loaded_catalog_id"] == CATALOG_LLAMA_8B
    assert body["loaded_instance_state"] == "green"
    assert body["path_b_state"] == path_b
    assert body["enrolled"] is enrolled

    ack = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    assert ack.status_code == 200, ack.text
    from conftest import mark_reserved_window_delivered
    mark_reserved_window_delivered(app, tenant_headers, lease["id"])
    done = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/complete",
        headers=tenant_headers,
    )
    assert done.status_code == 200, done.text

    stop_pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    stop_job = stop_pulled.json()
    assert stop_job["kind"] == "lease_stop"
    stopped = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{stop_job['job_id']}/result",
        headers=headers,
        json={"passed": True},
    )
    assert stopped.status_code == 200, stopped.text

    after_stop = await http_client.get(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}",
        headers=tenant_headers,
    )
    assert after_stop.json()["loaded_catalog_id"] == CATALOG_LLAMA_8B
    assert after_stop.json()["loaded_instance_state"] == "green"

    second = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert second.status_code == 201, second.text
    assert second.json()["device_id"] == str(FYBER_AGX_DEVICE_ID)
