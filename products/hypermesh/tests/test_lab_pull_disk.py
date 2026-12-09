from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""lab_pull dispatch stays off a host that cannot hold the weight."""


import uuid
from datetime import UTC, datetime, timedelta

import pytest

from hypermesh_service.domain.models import CertJob, DeviceHealth, JobKind, JobStatus
from hypermesh_service.lab_pull_disk import (
    lab_pull_bytes_required,
    next_agent_job,
)
from hypermesh_service.lab_queue import enqueue_lab_pull_job, ensure_catalog_stub
from hypermesh_service.persist import MemoryPersistSession, _sql_row, dump_for_persist
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import as_operator

CATALOG = "hf-bartowski-qwen2.5-32b-instruct-q4_k_m"
GIB = 1024**3
MODEL_SIZE = 20 * GIB


def _device(store, *, free: int | None, evictable: int | None = None):
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    updated = device.model_copy(update={"lab": True, "enrolled": True})
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = updated
    if free is not None or evictable is not None:
        store.device_health_for(MARKETPLACE_TENANT_ID)[device.id] = DeviceHealth(
            device_id=device.id,
            tenant_id=MARKETPLACE_TENANT_ID,
            disk_free_bytes=free,
            model_cache_evictable_bytes=evictable,
            received_at=datetime.now(UTC),
        )
    return updated


def _catalog(store, size: int | None):
    return ensure_catalog_stub(
        store,
        MARKETPLACE_TENANT_ID,
        catalog_id=CATALOG,
        class_id="agx-large",
        artifact_name="Qwen2.5 32B Instruct Q4_K_M",
        size_bytes=size,
    )


def _pull(store, device):
    return enqueue_lab_pull_job(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        device=device,
        catalog_id=CATALOG,
        file_hash="sha256:" + ("ab" * 32),
        source_ref="bartowski/Qwen2.5-32B-Instruct-GGUF@main/model.gguf",
    )


def test_lab_pull_skipped_when_disk_is_too_small() -> None:
    store = new_seeded_store()
    free = int(9.7 * GIB)
    device = _device(store, free=free)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    assert next_agent_job(store, device) is None
    stored = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id]
    assert stored.status is JobStatus.PENDING
    assert stored.kind is JobKind.LAB_PULL
    reason = stored.dispatch_skip_reason or ""
    assert "host disk free space" in reason
    assert str(free) in reason
    assert str(MODEL_SIZE) in reason
    assert "2 GiB" in reason
    needed = lab_pull_bytes_required(MODEL_SIZE)
    assert str(needed) in reason
    assert free < needed


def test_lab_pull_skipped_when_disk_free_space_is_unknown() -> None:
    store = new_seeded_store()
    device = _device(store, free=None)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    assert store.device_health_for(MARKETPLACE_TENANT_ID).get(device.id) is None
    assert next_agent_job(store, device) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert reason == "lab_pull skipped: health.disk_free_bytes is absent"
    assert "secret" not in reason


def test_lab_pull_dispatched_when_disk_covers_size_and_margin() -> None:
    store = new_seeded_store()
    needed = lab_pull_bytes_required(MODEL_SIZE)
    device = _device(store, free=needed)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    pull = pull.model_copy(update={"dispatch_skip_reason": "stale skip"})
    store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id] = pull
    handed = next_agent_job(store, device)
    assert handed is not None
    assert handed.id == pull.id
    assert handed.kind is JobKind.LAB_PULL
    assert handed.dispatch_skip_reason is None


def test_evictable_cache_makes_a_too_small_disk_fit() -> None:
    store = new_seeded_store()
    free = int(9.7 * GIB)
    needed = lab_pull_bytes_required(MODEL_SIZE)
    evictable = needed - free
    device = _device(store, free=free, evictable=evictable)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    handed = next_agent_job(store, device)
    assert handed is not None
    assert handed.id == pull.id
    assert handed.kind is JobKind.LAB_PULL
    assert handed.dispatch_skip_reason is None
    assert free < needed
    assert free + evictable == needed


def test_absent_evictable_cache_uses_free_bytes_only() -> None:
    store = new_seeded_store()
    needed = lab_pull_bytes_required(MODEL_SIZE)
    free = needed - 1
    device = _device(store, free=free, evictable=None)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    health = store.device_health_for(MARKETPLACE_TENANT_ID)[device.id]
    assert health.disk_free_bytes == free
    assert health.model_cache_evictable_bytes is None
    assert next_agent_job(store, device) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert "host disk free space" in reason
    assert str(free) in reason
    assert "evictable cache" not in reason


def test_evictable_cache_does_not_replace_absent_free_space() -> None:
    store = new_seeded_store()
    device = _device(store, free=None, evictable=100 * GIB)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    assert next_agent_job(store, device) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert reason == "lab_pull skipped: health.disk_free_bytes is absent"


def test_one_byte_under_the_margin_is_still_too_small() -> None:
    store = new_seeded_store()
    needed = lab_pull_bytes_required(MODEL_SIZE)
    device = _device(store, free=needed - 1)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    assert next_agent_job(store, device) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert "below model size" in reason


def test_unknown_catalog_size_fails_closed() -> None:
    store = new_seeded_store()
    device = _device(store, free=100 * GIB)
    _catalog(store, None)
    pull = _pull(store, device)
    assert next_agent_job(store, device) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert reason == "lab_pull skipped: catalog model size is unknown"


def test_disk_gate_holds_the_soak_for_a_20gib_model_on_9_7gib_free() -> None:
    """A held pull must not hand the host a soak of that same model."""

    from hypermesh_service.fleet_health import FleetHealthAccess, fleet_health_report
    from hypermesh_service.lab_pull_disk import register_lab_pull_hold_hook

    store = new_seeded_store()
    free = int(9.7 * GIB)
    device = _device(store, free=free)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    soak = CertJob(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        kind=JobKind.PATH_B,
        catalog_id=CATALOG,
        created_at=pull.created_at + timedelta(seconds=1),
    )
    store.jobs_for(MARKETPLACE_TENANT_ID)[soak.id] = soak
    seen: list[object] = []
    unregister = register_lab_pull_hold_hook(seen.append)
    try:
        assert next_agent_job(store, device) is None
        assert next_agent_job(store, device) is None
    finally:
        unregister()
    stored_pull = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id]
    stored_soak = store.jobs_for(MARKETPLACE_TENANT_ID)[soak.id]
    assert stored_pull.status is JobStatus.PENDING
    assert stored_pull.kind is JobKind.LAB_PULL
    assert stored_soak.status is JobStatus.PENDING
    assert stored_soak.kind is JobKind.PATH_B
    assert stored_soak.dispatch_skip_reason
    assert f"waiting on lab_pull {pull.id}" in stored_soak.dispatch_skip_reason
    assert str(free) in (stored_pull.dispatch_skip_reason or "")
    assert len(seen) == 1
    event = seen[0]
    assert event.count == 2
    assert event.reason == stored_pull.dispatch_skip_reason
    assert str(free) in event.reason
    report = fleet_health_report(
        store,
        MARKETPLACE_TENANT_ID,
        FleetHealthAccess(fleet_wide=True, host_org_id=None),
    )
    viewed = next(row for row in report.devices if row.device_id == device.id)
    assert viewed.held_pull_count == 2
    assert viewed.held_pull_reason == stored_pull.dispatch_skip_reason


def test_a_lease_job_still_dispatches_when_lab_pull_does_not_fit() -> None:
    store = new_seeded_store()
    device = _device(store, free=None)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    lease_job = CertJob(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        kind=JobKind.LEASE_START,
        lease_id=uuid.uuid4(),
        created_at=datetime.now(UTC) + timedelta(seconds=5),
    )
    store.jobs_for(MARKETPLACE_TENANT_ID)[lease_job.id] = lease_job
    handed = next_agent_job(store, device)
    assert handed is not None
    assert handed.id == lease_job.id
    finished = handed.model_copy(update={"status": JobStatus.PASSED})
    store.jobs_for(MARKETPLACE_TENANT_ID)[finished.id] = finished
    assert next_agent_job(store, device) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert reason == "lab_pull skipped: health.disk_free_bytes is absent"


def test_catalog_stub_stores_app_size_bytes() -> None:
    store = new_seeded_store()
    row = _catalog(store, MODEL_SIZE)
    assert row.size_bytes == MODEL_SIZE
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG].size_bytes == MODEL_SIZE


def test_disk_fields_survive_sql_row_and_a_new_store() -> None:
    from hypermesh_service.models import (
        HypermeshCatalogEntry,
        HypermeshDeviceHealth,
        HypermeshJob,
    )

    session = MemoryPersistSession()
    store = new_seeded_store(session)
    device = _device(store, free=int(9.7 * GIB), evictable=5 * GIB)
    catalog = _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    assert next_agent_job(store, device) is None
    stored_job = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id]
    health = store.device_health_for(MARKETPLACE_TENANT_ID)[device.id]

    health_row = _sql_row("device_health", dump_for_persist(health))
    catalog_row = _sql_row("catalog", dump_for_persist(catalog))
    job_row = _sql_row("jobs", dump_for_persist(stored_job))
    assert health_row["disk_free_bytes"] == int(9.7 * GIB)
    assert health_row["model_cache_evictable_bytes"] == 5 * GIB
    assert catalog_row["size_bytes"] == MODEL_SIZE
    assert job_row["dispatch_skip_reason"]
    assert "below model size" in job_row["dispatch_skip_reason"]
    assert set(health_row) <= {column.key for column in HypermeshDeviceHealth.__table__.columns}
    assert set(catalog_row) <= {column.key for column in HypermeshCatalogEntry.__table__.columns}
    assert set(job_row) <= {column.key for column in HypermeshJob.__table__.columns}
    HypermeshDeviceHealth(**health_row)
    HypermeshCatalogEntry(**catalog_row)
    HypermeshJob(**job_row)

    restored = HypermeshStore(session)
    again = restored.device_health_for(MARKETPLACE_TENANT_ID)[device.id]
    assert again.disk_free_bytes == int(9.7 * GIB)
    assert again.model_cache_evictable_bytes == 5 * GIB
    assert restored.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG].size_bytes == MODEL_SIZE
    assert "below model size" in (
        restored.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    )


def test_omitted_health_disk_free_bytes_is_stored_absent() -> None:
    """A health payload that leaves the field out replaces the previous value."""

    store = new_seeded_store()
    device = _device(store, free=100 * GIB)
    _catalog(store, MODEL_SIZE)
    pull = _pull(store, device)
    store.device_health_for(MARKETPLACE_TENANT_ID)[device.id] = DeviceHealth(
        device_id=device.id,
        tenant_id=MARKETPLACE_TENANT_ID,
        tunnel_state="allocated",
        disk_free_bytes=None,
        received_at=datetime.now(UTC),
    )
    assert next_agent_job(store, device) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert reason == "lab_pull skipped: health.disk_free_bytes is absent"


@pytest.mark.asyncio
async def test_heartbeat_stores_health_disk_free_bytes(
    http_client, app, tenant_headers
) -> None:
    from conftest import agent_headers

    from hypermesh_service.seed import (MARKETPLACE_TENANT_ID as tenant_id)

    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json={
            "class_id": "agx-large",
            "host_org_id": str(uuid.uuid4()),
            "serial": "DISK-FREE-HOST-01",
            "path_a": {
                "sku": "AGX Orin 64GB",
                "vendor": "NVIDIA",
                "module": "AGX Orin 64GB",
                "intake_result": "accepted",
                "identity": "disk-free-host-01",
            },
        },
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": created.json()["issued_enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    secret = enrolled.json()["device_secret"]
    free = int(9.7 * GIB)
    evictable = 12 * GIB
    headers = agent_headers(tenant_headers, secret)
    ignored = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={
            "device_id": device_id,
            "uptime_s": 30,
            "disk_free_bytes": free,
            "model_cache_evictable_bytes": evictable,
        },
    )
    assert ignored.status_code == 200, ignored.text
    store = app.state.hm_store
    assert store.device_health_for(tenant_id).get(uuid.UUID(device_id)) is None

    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={
            "device_id": device_id,
            "uptime_s": 30,
            "health": {
                "disk_free_bytes": free,
                "model_cache_evictable_bytes": evictable,
                "tunnel_state": "allocated",
            },
        },
    )
    assert beat.status_code == 200, beat.text
    row = store.device_health_for(tenant_id)[uuid.UUID(device_id)]
    assert row.disk_free_bytes == free
    assert row.model_cache_evictable_bytes == evictable
    assert row.tunnel_state == "allocated"
    assert secret not in str(row)
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=as_operator(tenant_headers))
    device_body = next(item for item in listed.json() if item["id"] == device_id)
    assert "disk_free_bytes" not in device_body
    assert "model_cache_evictable_bytes" not in device_body

    bare = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={"device_id": device_id, "uptime_s": 60},
    )
    assert bare.status_code == 200, bare.text
    kept = store.device_health_for(tenant_id)[uuid.UUID(device_id)]
    assert kept.disk_free_bytes == free
    assert kept.model_cache_evictable_bytes == evictable
    assert kept.received_at == row.received_at

    dropped_cache = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={
            "device_id": device_id,
            "health": {"disk_free_bytes": free, "tunnel_state": "allocated"},
        },
    )
    assert dropped_cache.status_code == 200, dropped_cache.text
    only_free = store.device_health_for(tenant_id)[uuid.UUID(device_id)]
    assert only_free.disk_free_bytes == free
    assert only_free.model_cache_evictable_bytes is None

    cleared = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={"device_id": device_id, "health": {"tunnel_state": "allocated"}},
    )
    assert cleared.status_code == 200, cleared.text
    absent = store.device_health_for(tenant_id)[uuid.UUID(device_id)]
    assert absent.disk_free_bytes is None
    assert absent.model_cache_evictable_bytes is None
    assert absent.tunnel_state == "allocated"


# AGX64-1 at 17:09:46 ET, catalog qwen2.5-32b iq2_m. The host reported this
# free space and did not send model_cache_evictable_bytes (hypermesh-host
# 157e2b8). The weight does not fit in free space alone.
INCIDENT_FREE = 9_655_214_080
INCIDENT_SIZE = 13_479_033_728
INCIDENT_CATALOG = "qwen2.5-32b iq2_m"


def _ready_lab(store, *, free: int | None, evictable: int | None = None):
    from hypermesh_service.domain.models import PathBState

    device = _device(store, free=free, evictable=evictable)
    updated = device.model_copy(
        update={"path_b_state": PathBState.GREEN, }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = updated
    return updated


def _incident_pulls(store) -> list:
    catalog_id = "qwen2.5-32b-iq2_m"
    return [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.kind == JobKind.LAB_PULL and job.catalog_id == catalog_id
    ]


async def test_incident_pull_is_not_queued_when_free_space_cannot_hold_it() -> None:
    """Absent evictable bytes are not extra room. The pull is not offered."""

    from fastapi import HTTPException

    from hypermesh_service.lab_queue import NO_DISK_FOR_LAB, queue_lab_soak_for_class

    store = new_seeded_store()
    _ready_lab(store, free=INCIDENT_FREE, evictable=None)

    with pytest.raises(HTTPException) as first:
        await queue_lab_soak_for_class(
            store,
            tenant_id=MARKETPLACE_TENANT_ID,
            class_id="agx-large",
            catalog_id=INCIDENT_CATALOG,
            size_bytes=INCIDENT_SIZE,
        )
    assert first.value.status_code == 409
    assert first.value.detail == NO_DISK_FOR_LAB
    assert _incident_pulls(store) == []

    with pytest.raises(HTTPException) as again:
        await queue_lab_soak_for_class(
            store,
            tenant_id=MARKETPLACE_TENANT_ID,
            class_id="agx-large",
            catalog_id=INCIDENT_CATALOG,
            size_bytes=INCIDENT_SIZE,
        )
    assert again.value.status_code == 409
    assert again.value.detail == NO_DISK_FOR_LAB
    assert _incident_pulls(store) == []


async def test_restart_and_requeue_do_not_dispatch_a_pull_the_report_cannot_hold() -> None:
    """A process bounce reloads the last report and still refuses the pull."""

    from fastapi import HTTPException

    from hypermesh_service.lab_queue import NO_DISK_FOR_LAB, queue_lab_soak_for_class

    session = MemoryPersistSession()
    store = new_seeded_store(session)
    device = _ready_lab(store, free=lab_pull_bytes_required(INCIDENT_SIZE), evictable=None)
    queued_device, _soak, pull = await queue_lab_soak_for_class(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id=INCIDENT_CATALOG,
        size_bytes=INCIDENT_SIZE,
    )
    assert queued_device.id == device.id
    assert pull is not None

    store.device_health_for(MARKETPLACE_TENANT_ID)[device.id] = DeviceHealth(
        device_id=device.id,
        tenant_id=MARKETPLACE_TENANT_ID,
        disk_free_bytes=INCIDENT_FREE,
        model_cache_evictable_bytes=None,
        received_at=datetime.now(UTC),
    )
    # Stale process memory still says the disk was large enough.
    store.device_health[MARKETPLACE_TENANT_ID][device.id] = DeviceHealth(
        device_id=device.id,
        tenant_id=MARKETPLACE_TENANT_ID,
        disk_free_bytes=100 * GIB,
        model_cache_evictable_bytes=None,
        received_at=datetime.now(UTC),
    )
    assert next_agent_job(store, device) is None
    assert store.next_pending_job(MARKETPLACE_TENANT_ID, device.id) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert "below model size" in reason
    assert "evictable cache" not in reason
    assert str(INCIDENT_FREE) in reason

    restarted = new_seeded_store(session)
    bounced = restarted.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    # Seed retires the placeholder's lab bit on boot. The pending pull remains.
    bounced = bounced.model_copy(update={"lab": True, "enrolled": True})
    restarted.devices_for(MARKETPLACE_TENANT_ID)[bounced.id] = bounced
    assert next_agent_job(restarted, bounced) is None
    assert restarted.next_pending_job(MARKETPLACE_TENANT_ID, bounced.id) is None

    with pytest.raises(HTTPException) as retry:
        await queue_lab_soak_for_class(
            restarted,
            tenant_id=MARKETPLACE_TENANT_ID,
            class_id="agx-large",
            catalog_id=INCIDENT_CATALOG,
            size_bytes=INCIDENT_SIZE,
        )
    assert retry.value.status_code == 409
    assert retry.value.detail == NO_DISK_FOR_LAB
    assert next_agent_job(restarted, bounced) is None
    assert len(_incident_pulls(restarted)) == 1


def test_missing_disk_fields_do_not_dispatch_over_stale_memory() -> None:
    """A health row that omitted free space is not room, even if memory says so."""

    session = MemoryPersistSession()
    store = new_seeded_store(session)
    device = _device(store, free=100 * GIB, evictable=50 * GIB)
    _catalog(store, INCIDENT_SIZE)
    pull = _pull(store, device)
    payload = session.rows["device_health"][str(MARKETPLACE_TENANT_ID)][str(device.id)]
    payload.pop("disk_free_bytes", None)
    payload.pop("model_cache_evictable_bytes", None)
    store.device_health[MARKETPLACE_TENANT_ID][device.id] = DeviceHealth(
        device_id=device.id,
        tenant_id=MARKETPLACE_TENANT_ID,
        disk_free_bytes=100 * GIB,
        model_cache_evictable_bytes=50 * GIB,
        received_at=datetime.now(UTC),
    )

    assert next_agent_job(store, device) is None
    assert store.next_pending_job(MARKETPLACE_TENANT_ID, device.id) is None
    reason = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason or ""
    assert reason == "lab_pull skipped: health.disk_free_bytes is absent"

    restarted = HypermeshStore(session)
    bounced = restarted.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    assert next_agent_job(restarted, bounced) is None
    assert (
        restarted.jobs_for(MARKETPLACE_TENANT_ID)[pull.id].dispatch_skip_reason
        == "lab_pull skipped: health.disk_free_bytes is absent"
    )


def test_plain_kind_value_cannot_skip_the_disk_gate() -> None:
    """A lab_pull whose kind is the stored string still stays pending."""

    store = new_seeded_store()
    device = _device(store, free=INCIDENT_FREE, evictable=None)
    _catalog(store, INCIDENT_SIZE)
    pull = CertJob.model_construct(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        kind="lab_pull",
        status=JobStatus.PENDING,
        created_at=datetime.now(UTC),
        catalog_id=CATALOG,
        dispatch_skip_reason=None,
    )
    store.jobs.setdefault(MARKETPLACE_TENANT_ID, {})[pull.id] = pull

    assert next_agent_job(store, device) is None
    stored = store.jobs_for(MARKETPLACE_TENANT_ID)[pull.id]
    assert stored.status is JobStatus.PENDING
    reason = stored.dispatch_skip_reason or ""
    assert "below model size" in reason
    assert "evictable cache" not in reason


async def test_lab_pull_is_dispatched_before_its_soak_when_disk_is_sufficient() -> None:
    from hypermesh_service.lab_queue import queue_lab_soak_for_class

    store = new_seeded_store(MemoryPersistSession())
    device = _ready_lab(store, free=100 * GIB, evictable=None)
    _, soak, pull = await queue_lab_soak_for_class(
        store, tenant_id=MARKETPLACE_TENANT_ID, class_id="agx-large",
        catalog_id=INCIDENT_CATALOG, size_bytes=INCIDENT_SIZE,
    )
    assert pull is not None and pull.created_at <= soak.created_at
    assert next_agent_job(store, device).id == pull.id


async def test_refused_lab_reservation_persists_neither_job(monkeypatch) -> None:
    from fastapi import HTTPException

    from hypermesh_service import lab_queue

    store = new_seeded_store(MemoryPersistSession())
    _ready_lab(store, free=100 * GIB, evictable=None)

    monkeypatch.setattr(store, "reserve_lab_jobs", lambda *_: False)
    with pytest.raises(HTTPException):
        await lab_queue.queue_lab_soak_for_class(
            store, tenant_id=MARKETPLACE_TENANT_ID, class_id="agx-large",
            catalog_id=INCIDENT_CATALOG, size_bytes=INCIDENT_SIZE,
        )
    assert _incident_pulls(store) == []
