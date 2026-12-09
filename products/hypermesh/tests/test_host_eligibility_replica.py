from host_fixture import FYBER_AGX_DEVICE_ID
"""Placement reads must observe changes made through a sibling plane replica."""

import logging
import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.domain.models import (
    CertJob, DeviceHealth, JobKind, JobStatus, Lease, LeaseKind, LeaseStatus,
    LoadedInstanceState, PathBState, SellState,
)
from hypermesh_service.leases import list_renter_host_devices
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store

TENANT = MARKETPLACE_TENANT_ID
MODEL = CATALOG_LLAMA_8B


def setup_stores():
    persist = MemoryPersistSession()
    writer = new_seeded_store(persist)
    device = writer.devices_for(TENANT)[FYBER_AGX_DEVICE_ID].model_copy(update={
        "enrolled": True, "path_b_state": PathBState.GREEN,
        "sell_state": SellState.SELLING, "loaded_catalog_id": None, "loaded_instance_state": LoadedInstanceState.NONE,
        "last_heartbeat_at": datetime.now(UTC),
    })
    writer.devices_for(TENANT)[device.id] = device
    writer.device_health_for(TENANT)[device.id] = DeviceHealth(
        tenant_id=TENANT, device_id=device.id, disk_free_bytes=64 * 1024**3,
        received_at=datetime.now(UTC),
    )
    return writer, HypermeshStore(persist), device


def ids(store):
    return [row.id for row in list_renter_host_devices(store, TENANT, MODEL)]


@pytest.mark.parametrize("table,key,field,missing", [
    ("catalog", MODEL, "size_bytes", None),
    ("classes", "agx-large", "memory_gb", 0),
])
def test_metadata_repair_and_regression_are_visible_without_restart(table, key, field, missing):
    writer, reader, device = setup_stores()
    view = getattr(writer, table + "_for")(TENANT)
    good = view[key]
    view[key] = good.model_copy(update={field: missing})
    reader = HypermeshStore(writer._persist)
    assert ids(reader) == []
    view[key] = good
    assert ids(reader) == [device.id]
    view[key] = good.model_copy(update={field: missing})
    assert ids(reader) == []


def test_completed_compact_cert_does_not_remain_pending_on_other_replica():
    writer, reader, device = setup_stores()
    job = CertJob(id=uuid.uuid4(), tenant_id=TENANT, device_id=device.id,
                  kind=JobKind.COMPACT_CERT, status=JobStatus.PENDING,
                  created_at=datetime.now(UTC))
    writer.jobs_for(TENANT)[job.id] = job
    assert ids(reader) == []
    writer.jobs_for(TENANT)[job.id] = job.model_copy(update={"status": JobStatus.PASSED})
    assert ids(reader) == [device.id]
    writer.jobs_for(TENANT)[job.id] = job
    assert ids(reader) == []


def test_lease_created_and_closed_elsewhere_changes_availability():
    writer, reader, device = setup_stores()
    lease = Lease(id=uuid.uuid4(), tenant_id=TENANT, device_id=device.id,
                  renter_user_id=uuid.uuid4(), kind=LeaseKind.P2_LOADED_MODEL,
                  status=LeaseStatus.ACTIVE, class_id=device.class_id,
                  catalog_id=MODEL, reserved_hours=1, created_at=datetime.now(UTC))
    assert ids(reader) == [device.id]
    writer.leases_for(TENANT)[lease.id] = lease
    assert ids(reader) == []
    writer.leases_for(TENANT)[lease.id] = lease.model_copy(update={"status": LeaseStatus.ENDED})
    assert ids(reader) == [device.id]


def test_persistence_failure_is_not_reported_as_no_hosts(monkeypatch):
    writer, reader, device = setup_stores()
    assert ids(reader) == [device.id]
    original = reader._persist.load_rows

    def fail(table, tenant_id, *, strict=False):
        if table == "jobs":
            assert strict is True
            raise RuntimeError("database unavailable")
        return original(table, tenant_id, strict=strict)

    monkeypatch.setattr(reader._persist, "load_rows", fail)
    with pytest.raises(RuntimeError, match="database unavailable"):
        ids(reader)


@pytest.mark.parametrize("missing,reason", [
    ("size", "catalog_size_missing"),
    ("disk", "health.disk_free_bytes is absent"),
])
def test_empty_selection_logs_missing_input_without_changing_renter_response(caplog, missing, reason):
    writer, reader, device = setup_stores()
    if missing == "size":
        entry = writer.catalog_for(TENANT)[MODEL]
        writer.catalog_for(TENANT)[MODEL] = entry.model_copy(update={"size_bytes": None})
    else:
        del writer.device_health_for(TENANT)[device.id]
    with caplog.at_level(logging.INFO, logger="hypermesh_service.leases"):
        assert ids(reader) == []
    assert str(device.id) in caplog.text
    assert reason in caplog.text


@pytest.mark.parametrize("tables,unrelated", [
    (("classes", "catalog", "jobs"), "leases"),
    (("leases",), "catalog"),
])
def test_listing_refresh_does_not_read_unrelated_tables(monkeypatch, tables, unrelated):
    writer, reader, device = setup_stores()
    original = reader._persist.load_rows
    seen = []

    def checked(table, tenant_id, *, strict=False):
        assert table != unrelated
        assert strict is True
        seen.append(table)
        return original(table, tenant_id, strict=strict)

    monkeypatch.setattr(reader._persist, "load_rows", checked)
    reader.reload_host_eligibility(TENANT, tables=tables)
    assert set(seen) == set(tables)
