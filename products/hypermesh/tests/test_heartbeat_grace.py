from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Grace wait after a plane restart, and activation that loses to a refund."""


import asyncio
import time
import uuid
from unittest.mock import AsyncMock
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from prometheus_client.parser import text_string_to_metric_families

from api.infrastructure.messaging import tenant_event_publisher as publisher_mod
from api.infrastructure.messaging.tenant_event_publisher import set_tenant_event_publisher
from api.infrastructure.metrics import render_metrics
from hypermesh_service.domain.models import (
    CertJob,
    DeviceHealth,
    JobKind,
    Lease,
    LeaseCreate,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    PathBState,
    PlaneRole,
    SellState,
    TicketPurpose,
    Tunnel,
    TunnelStatus,
)
from hypermesh_service.events import LEASE_STARTED_V1
from hypermesh_service.fleet_health import LEASE_START_STALE
from hypermesh_service.heartbeat_grace import (
    CODE_HOST_UNAVAILABLE_TRANSIENT,
    REASON_HANDSHAKE,
    REASON_HEARTBEAT,
    REASON_PLANE_BOOT,
    HostUnavailableTransient,
    heartbeat_notify_payload,
    note_heartbeat,
    parse_heartbeat_notify,
    reserve_grace_wait,
    set_process_started_at,
    wait_reasons,
)
from hypermesh_service.leases import (
    P2_NOTHING_CERTIFIED,
    _enqueue_lease_start,
    apply_job_result,
    enqueue_lease_start_when_fresh,
    fail_lease,
    pick_device,
    pick_device_with_grace,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import DEFAULT_RENTER_SUB


def _now() -> datetime:
    return datetime.now(UTC)


def _arm(store, *, age_s: float | None, selling: bool = True):
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    heartbeat = None if age_s is None else _now() - timedelta(seconds=age_s)
    updated = device.model_copy(
        update={
            "last_heartbeat_at": heartbeat,
            "sell_state": SellState.SELLING if selling else device.sell_state,
            "loaded_catalog_id": CATALOG_LLAMA_8B,
            "loaded_instance_state": LoadedInstanceState.GREEN,
            "path_b_state": PathBState.GREEN,
            "enrolled": True,
            "role": PlaneRole.HOST,
            }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[updated.id] = updated
    return updated


def _body(*, device_id: uuid.UUID | None = None) -> LeaseCreate:
    purpose = TicketPurpose.RENTER if device_id is not None else None
    return LeaseCreate(request_id=uuid.uuid4(),
        kind=LeaseKind.P2_LOADED_MODEL,
        catalog_id=CATALOG_LLAMA_8B,
        device_id=device_id,
        renter_user_id=uuid.uuid4(),
        purpose=purpose,
    )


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
        gross_cents=1800,
        created_at=_now(),
    )


def _opt_in(monkeypatch, *, wait_s: str, poll_s: str = "0.02") -> None:
    set_process_started_at(_now())
    monkeypatch.setenv("HYPERMESH_HEARTBEAT_GRACE_WAIT_S", wait_s)
    monkeypatch.setenv("HYPERMESH_HEARTBEAT_GRACE_POLL_S", poll_s)


def _record_handshake(store, device, *, age_s: int, received_at: datetime) -> None:
    store.device_health_for(device.tenant_id)[device.id] = DeviceHealth(
        device_id=device.id,
        tenant_id=device.tenant_id,
        handshake_age_s=age_s,
        received_at=received_at,
    )


def _sample(name: str, labels: dict[str, str]) -> float:
    text = render_metrics().decode()
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            if sample.name == name and sample.labels == labels:
                return float(sample.value)
    return 0.0


def _lease_json(*, device_id: uuid.UUID | None = None) -> dict[str, str]:
    body = {"request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "renter_user_id": DEFAULT_RENTER_SUB,
    }
    if device_id is not None:
        body["device_id"] = str(device_id)
        body["purpose"] = "renter"
    return body


async def test_restart_then_request_succeeds_after_the_next_beat(monkeypatch) -> None:
    _opt_in(monkeypatch, wait_s="1", poll_s="5")
    store = new_seeded_store()
    device = _arm(store, age_s=200)
    loaded = device.loaded_catalog_id

    async def _beat() -> None:
        await asyncio.sleep(0.05)
        current = store.devices_for(MARKETPLACE_TENANT_ID)[device.id]
        store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = current.model_copy(
            update={"last_heartbeat_at": _now()}
        )
        note_heartbeat(MARKETPLACE_TENANT_ID, device.id)

    started = time.monotonic()
    picked, _done = await asyncio.gather(
        pick_device_with_grace(store, MARKETPLACE_TENANT_ID, _body()),
        _beat(),
    )
    assert time.monotonic() - started < 0.8
    assert picked.id == device.id
    assert store.devices_for(MARKETPLACE_TENANT_ID)[device.id].loaded_catalog_id == loaded


async def test_dead_host_is_503_after_the_grace_window(monkeypatch) -> None:
    _opt_in(monkeypatch, wait_s="0.25")
    store = new_seeded_store()
    device = _arm(store, age_s=200)
    started = time.monotonic()
    with pytest.raises(HostUnavailableTransient) as exc:
        await pick_device_with_grace(store, MARKETPLACE_TENANT_ID, _body())
    elapsed = time.monotonic() - started
    assert elapsed >= 0.2
    assert elapsed < 1.0
    assert exc.value.status_code == 503
    assert exc.value.code == CODE_HOST_UNAVAILABLE_TRANSIENT
    assert exc.value.retry_after_s == 1
    kept = store.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    assert kept.loaded_catalog_id == CATALOG_LLAMA_8B
    assert list(store.leases_for(MARKETPLACE_TENANT_ID).values()) == []


async def test_long_dead_host_does_not_wait_during_boot(monkeypatch) -> None:
    set_process_started_at(_now())
    monkeypatch.setenv("HYPERMESH_HEARTBEAT_GRACE_WAIT_S", "2")
    store = new_seeded_store()
    device = _arm(store, age_s=3 * 24 * 3600)
    _record_handshake(store, device, age_s=10, received_at=_now())
    assert wait_reasons(store, device) == frozenset()
    grace_wait = AsyncMock(side_effect=AssertionError("ineligible host must not enter grace wait"))
    monkeypatch.setattr("hypermesh_service.leases.await_grace_window", grace_wait)
    with pytest.raises(HostUnavailableTransient) as exc:
        await pick_device_with_grace(store, MARKETPLACE_TENANT_ID, _body())
    grace_wait.assert_not_awaited()
    assert exc.value.status_code == 503


async def test_boot_grace_covers_a_host_that_was_alive_before_start() -> None:
    set_process_started_at(_now() - timedelta(seconds=100))
    store = new_seeded_store()
    device = _arm(store, age_s=250)
    assert REASON_HEARTBEAT not in wait_reasons(store, device)
    assert wait_reasons(store, device) == frozenset({REASON_PLANE_BOOT})


async def test_dead_host_outside_grace_does_not_wait(monkeypatch) -> None:
    set_process_started_at(_now() - timedelta(days=1))
    monkeypatch.setenv("HYPERMESH_HEARTBEAT_GRACE_WAIT_S", "2")
    store = new_seeded_store()
    device = _arm(store, age_s=600)
    _record_handshake(store, device, age_s=10, received_at=_now())
    assert wait_reasons(store, device) == frozenset()
    grace_wait = AsyncMock(side_effect=AssertionError("ineligible host must not enter grace wait"))
    monkeypatch.setattr("hypermesh_service.leases.await_grace_window", grace_wait)
    with pytest.raises(HostUnavailableTransient) as exc:
        await pick_device_with_grace(store, MARKETPLACE_TENANT_ID, _body())
    grace_wait.assert_not_awaited()
    assert exc.value.status_code == 503


def test_recent_handshake_inside_grace_is_a_wait_reason_not_eligibility() -> None:
    set_process_started_at(_now())
    store = new_seeded_store()
    device = _arm(store, age_s=200)
    _record_handshake(store, device, age_s=10, received_at=_now())
    reasons = wait_reasons(store, device)
    assert REASON_PLANE_BOOT in reasons
    assert REASON_HANDSHAKE in reasons
    with pytest.raises(HTTPException) as exc:
        pick_device(store, MARKETPLACE_TENANT_ID, _body())
    assert exc.value.status_code == 409
    assert exc.value.detail == P2_NOTHING_CERTIFIED


def test_slightly_stale_heartbeat_is_its_own_wait_reason() -> None:
    set_process_started_at(_now() - timedelta(days=1))
    store = new_seeded_store()
    device = _arm(store, age_s=180 + 20)
    assert wait_reasons(store, device) == frozenset({REASON_HEARTBEAT})


async def test_bound_device_is_not_replaced_by_a_fresh_peer(monkeypatch) -> None:
    _opt_in(monkeypatch, wait_s="0.2")
    store = new_seeded_store()
    stale = _arm(store, age_s=200)
    other = stale.model_copy(
        update={
            "id": uuid.uuid4(),
            "serial": "other-box",
            "last_heartbeat_at": _now(),
        }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[other.id] = other
    with pytest.raises(HostUnavailableTransient):
        await pick_device_with_grace(
            store, MARKETPLACE_TENANT_ID, _body(device_id=stale.id)
        )
    assert list(store.leases_for(MARKETPLACE_TENANT_ID).values()) == []


async def test_live_lease_conflict_stays_409(http_client, tenant_headers, app) -> None:
    store = app.state.hm_store
    device = _arm(store, age_s=1)
    active = _lease(device, status=LeaseStatus.ACTIVE)
    store.leases_for(MARKETPLACE_TENANT_ID)[active.id] = active
    refused = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_json(),
    )
    assert refused.status_code == 409
    assert refused.json()["detail"] == "Device already has a live lease"
    assert refused.json().get("code") != CODE_HOST_UNAVAILABLE_TRANSIENT


@pytest.mark.catalog_gate
async def test_uncertified_catalog_stays_409(http_client, tenant_headers) -> None:
    refused = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_json(),
    )
    assert refused.status_code == 409
    body = refused.json()
    assert body["code"] == "catalog_uncertified"
    assert body["code"] != CODE_HOST_UNAVAILABLE_TRANSIENT


async def test_http_503_records_transient_and_retry_after(
    http_client, tenant_headers, app, monkeypatch
) -> None:
    _opt_in(monkeypatch, wait_s="0.05")
    store = app.state.hm_store
    _arm(store, age_s=200)
    before = _sample("hypermesh_host_selection_total", {"outcome": "transient_503"})
    refused = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_json(),
    )
    assert refused.status_code == 503, refused.text
    assert refused.json()["code"] == CODE_HOST_UNAVAILABLE_TRANSIENT
    assert refused.headers["retry-after"] == "1"
    assert _sample("hypermesh_host_selection_total", {"outcome": "transient_503"}) == before + 1


async def test_http_restart_returns_503_then_a_later_beat_can_place(
    http_client, tenant_headers, app, monkeypatch
) -> None:
    _opt_in(monkeypatch, wait_s="0.25")
    store = app.state.hm_store
    device = _arm(store, age_s=200)
    dead = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_json(),
    )
    assert dead.status_code == 503, dead.text
    assert dead.json()["detail"] == "host heartbeat is not fresh"
    current = store.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = current.model_copy(
        update={"last_heartbeat_at": _now()}
    )
    placed = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_json(),
    )
    assert placed.status_code == 201, placed.text
    assert placed.json()["device_id"] == str(device.id)


async def test_lease_start_waits_for_the_next_beat_and_refuses_a_dead_host(monkeypatch) -> None:
    _opt_in(monkeypatch, wait_s="0.25")
    store = new_seeded_store()
    device = _arm(store, age_s=200)
    dead = _lease(device, status=LeaseStatus.PAID)
    store.leases_for(MARKETPLACE_TENANT_ID)[dead.id] = dead
    with pytest.raises(HostUnavailableTransient) as exc:
        await enqueue_lease_start_when_fresh(store, dead)
    assert exc.value.status_code == 503
    assert store.leases_for(MARKETPLACE_TENANT_ID)[dead.id].status is LeaseStatus.PAID

    _opt_in(monkeypatch, wait_s="1", poll_s="5")
    paid = _lease(device, status=LeaseStatus.PAID)
    store.leases_for(MARKETPLACE_TENANT_ID)[paid.id] = paid

    async def _beat() -> None:
        await asyncio.sleep(0.05)
        current = store.devices_for(MARKETPLACE_TENANT_ID)[device.id]
        store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = current.model_copy(
            update={"last_heartbeat_at": _now()}
        )
        note_heartbeat(MARKETPLACE_TENANT_ID, device.id)

    job, _done = await asyncio.gather(
        enqueue_lease_start_when_fresh(store, paid),
        _beat(),
    )
    assert job.kind is JobKind.LEASE_START
    assert job.lease_id == paid.id


def test_sync_lease_start_still_refuses_a_stale_host() -> None:
    store = new_seeded_store()
    device = _arm(store, age_s=600)
    paid = _lease(device, status=LeaseStatus.PAID)
    store.leases_for(MARKETPLACE_TENANT_ID)[paid.id] = paid
    with pytest.raises(HTTPException) as exc:
        _enqueue_lease_start(store, paid)
    assert exc.value.status_code == 409
    assert exc.value.detail == LEASE_START_STALE


def test_heartbeat_notify_payload_names_one_device() -> None:
    tenant_id = uuid.uuid4()
    device_id = uuid.uuid4()
    payload = heartbeat_notify_payload(tenant_id, device_id)
    assert parse_heartbeat_notify(payload) == (tenant_id, device_id)
    assert parse_heartbeat_notify("not-a-pair") is None


async def test_waiter_cap_returns_503_without_waiting(monkeypatch) -> None:
    _opt_in(monkeypatch, wait_s="2")
    monkeypatch.setenv("HYPERMESH_HEARTBEAT_GRACE_MAX_WAITERS", "1")
    store = new_seeded_store()
    device = _arm(store, age_s=200)
    held = reserve_grace_wait(MARKETPLACE_TENANT_ID, [device.id])
    assert held is not None
    started = time.monotonic()
    try:
        with pytest.raises(HostUnavailableTransient) as exc:
            await pick_device_with_grace(store, MARKETPLACE_TENANT_ID, _body())
    finally:
        held.release()
    assert time.monotonic() - started < 0.3
    assert exc.value.status_code == 503
    assert exc.value.retry_after_s == 2


async def test_per_device_waiter_cap_returns_503_without_waiting(monkeypatch) -> None:
    _opt_in(monkeypatch, wait_s="2")
    monkeypatch.setenv("HYPERMESH_HEARTBEAT_GRACE_MAX_WAITERS_PER_DEVICE", "1")
    store = new_seeded_store()
    device = _arm(store, age_s=200)
    held = reserve_grace_wait(MARKETPLACE_TENANT_ID, [device.id])
    assert held is not None
    started = time.monotonic()
    try:
        with pytest.raises(HostUnavailableTransient) as exc:
            await enqueue_lease_start_when_fresh(store, _lease(device, status=LeaseStatus.PAID))
    finally:
        held.release()
    assert time.monotonic() - started < 0.3
    assert exc.value.status_code == 503


async def test_activation_during_refund_stays_failed_without_a_start(monkeypatch) -> None:
    """A passed start that lands while the refund is in flight does not activate.

    The replica still has STARTING in memory. Persist already has ``failed_at``,
    so the conditional claim loses and no ticket or started event is issued.
    """

    store = new_seeded_store(MemoryPersistSession())
    device = _arm(store, age_s=1)
    lease = _lease(device, status=LeaseStatus.STARTING)
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    now = _now()
    tunnel = Tunnel(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=lease.id,
        device_id=device.id,
        status=TunnelStatus.ALLOCATED,
        endpoint="203.0.113.10:51820",
        server_public_key="server-pub",
        allowed_ips="10.8.0.2/32",
        client_address="10.8.0.2",
        ack_applied=True,
        created_at=now,
    )
    store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] = tunnel
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        kind=JobKind.LEASE_START,
        lease_id=lease.id,
        catalog_id=CATALOG_LLAMA_8B,
        created_at=now,
    )
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id] = job
    replica = HypermeshStore(store._persist)
    image_hash = "ab" * 32

    class _UnchargeStarts:
        def __init__(self) -> None:
            self.calls = 0

        async def uncharge_undelivered(self, **_kwargs: object) -> None:
            self.calls += 1
            pending = replica.jobs_for(MARKETPLACE_TENANT_ID)[job.id]
            await apply_job_result(
                replica,
                MARKETPLACE_TENANT_ID,
                pending,
                passed=True,
                image_hash=image_hash,
            )

    payment = _UnchargeStarts()
    events: list[str] = []

    class _Sink:
        async def publish(self, *, tenant_id, event_type: str, payload: dict, correlation_id=None) -> None:
            events.append(event_type)

    previous = publisher_mod._publisher
    set_tenant_event_publisher(_Sink())
    try:
        failed = await fail_lease(
            store,
            MARKETPLACE_TENANT_ID,
            lease.id,
            reason="lease_start_timeout",
            payment=payment,  # type: ignore[arg-type]
        )
    finally:
        set_tenant_event_publisher(previous)

    assert failed.status is LeaseStatus.FAILED
    assert failed.activated_at is None
    assert payment.calls == 1
    assert LEASE_STARTED_V1 not in events
    assert store.tickets_for(MARKETPLACE_TENANT_ID).get(lease.id) is None
    assert replica.tickets_for(MARKETPLACE_TENANT_ID).get(lease.id) is None
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.FAILED
    assert replica.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is not LeaseStatus.ACTIVE
