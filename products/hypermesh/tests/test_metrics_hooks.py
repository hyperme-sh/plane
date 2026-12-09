from __future__ import annotations
from host_fixture import FYBER_HOST_ORG_ID
"""Host selection and lease failure update the shared Prometheus series."""


import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from prometheus_client.parser import text_string_to_metric_families

from api.infrastructure.metrics import finish_host_selection, render_metrics
from hypermesh_service.domain.models import (
    Device,
    Lease,
    LeaseCreate,
    LeaseKind,
    LeaseStatus,
    PathAAttest,
    PathBState,
)
from hypermesh_service.leases import fail_lease, pick_device
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore


def _sample(name: str, labels: dict[str, str]) -> float:
    text = render_metrics().decode()
    for family in text_string_to_metric_families(text):
        for sample in family.samples:
            if sample.name == name and sample.labels == labels:
                return float(sample.value)
    return 0.0


def _device(*, heartbeat_at: datetime | None) -> Device:
    return Device(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        host_org_id=FYBER_HOST_ORG_ID,
        serial="AGX64-METRICS",
        path_a=PathAAttest(
            sku="AGX Orin 64GB",
            vendor="NVIDIA",
            module="AGX Orin 64GB",
            intake_result="accepted",
            identity="metrics-host",
        ),
        path_b_state=PathBState.GREEN,
        enrolled=True,
        last_heartbeat_at=heartbeat_at,
        created_at=datetime.now(UTC),
    )


def _body() -> LeaseCreate:
    return LeaseCreate(request_id=uuid.uuid4(),
        kind=LeaseKind.P1_HARDWARE,
        class_id="agx-large",
    )


def test_stale_host_records_grace_wait_and_still_conflicts() -> None:
    store = HypermeshStore()
    device = _device(heartbeat_at=datetime.now(UTC) - timedelta(seconds=1000))
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device
    before = _sample("hypermesh_host_selection_total", {"outcome": "grace_wait"})
    with pytest.raises(HTTPException) as raised:
        pick_device(store, MARKETPLACE_TENANT_ID, _body())
    assert raised.value.status_code == 409
    finish_host_selection(409)
    assert _sample("hypermesh_host_selection_total", {"outcome": "grace_wait"}) == before + 1


def test_fresh_host_records_success() -> None:
    store = HypermeshStore()
    device = _device(heartbeat_at=datetime.now(UTC))
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device
    before = _sample("hypermesh_host_selection_total", {"outcome": "success"})
    chosen = pick_device(store, MARKETPLACE_TENANT_ID, _body())
    assert chosen.id == device.id
    finish_host_selection(201)
    assert _sample("hypermesh_host_selection_total", {"outcome": "success"}) == before + 1


def test_no_host_records_conflict() -> None:
    store = HypermeshStore()
    before = _sample("hypermesh_host_selection_total", {"outcome": "conflict_409"})
    with pytest.raises(HTTPException) as raised:
        pick_device(store, MARKETPLACE_TENANT_ID, _body())
    assert raised.value.status_code == 409
    finish_host_selection(409)
    assert _sample("hypermesh_host_selection_total", {"outcome": "conflict_409"}) == before + 1


@pytest.mark.asyncio
async def test_fail_lease_increments_reason_code() -> None:
    store = HypermeshStore()
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P1_HARDWARE,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    before = _sample(
        "hypermesh_leases_total",
        {"event": "failed", "reason": "lease_stop_failed"},
    )
    failed = await fail_lease(
        store,
        MARKETPLACE_TENANT_ID,
        lease.id,
        reason="lease_stop_failed",
    )
    assert failed.status is LeaseStatus.FAILED
    assert _sample(
        "hypermesh_leases_total",
        {"event": "failed", "reason": "lease_stop_failed"},
    ) == before + 1


def test_failed_heartbeat_snapshot_keeps_the_last_value(monkeypatch: pytest.MonkeyPatch) -> None:
    from api.infrastructure.metrics import clear_heartbeat_snapshot, publish_heartbeat_snapshot
    from hypermesh_service.fleet_health import publish_heartbeat_metrics

    device_id = str(uuid.uuid4())
    clear_heartbeat_snapshot()
    seen = 1_700_000_000.0
    publish_heartbeat_snapshot({device_id: (seen, 180.0)})

    def boom(_store: HypermeshStore) -> dict[str, tuple[float, float]]:
        raise RuntimeError("dictionary changed size during iteration")

    monkeypatch.setattr("hypermesh_service.fleet_health.heartbeat_metrics_snapshot", boom)
    publish_heartbeat_metrics(HypermeshStore())
    try:
        assert _sample(
            "hypermesh_host_heartbeat_age_seconds", {"device_id": device_id}
        ) > 4.0
        assert "dictionary changed size" not in render_metrics().decode()
    finally:
        clear_heartbeat_snapshot()
