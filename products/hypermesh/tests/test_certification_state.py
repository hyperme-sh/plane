from host_fixture import FYBER_AGX_DEVICE_ID
"""Badge state follows plane records without granting certification."""

import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.certification_state import catalog_certification_state, pending_soak_catalog_ids
from hypermesh_service.domain.models import CertJob, JobKind, JobStatus, PathBState
from hypermesh_service.leases import to_renter_host
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store


@pytest.mark.parametrize("kind,status,lab,same_class,expected", [
    (JobKind.PATH_B, JobStatus.PENDING, True, True, "soak_pending"),
    (JobKind.PATH_B, JobStatus.FAILED, True, True, "candidate"),
    (JobKind.PATH_B, JobStatus.PASSED, True, True, "candidate"),
    (JobKind.COMPACT_CERT, JobStatus.PENDING, True, True, "candidate"),
    (JobKind.PATH_B, JobStatus.PENDING, False, True, "candidate"),
    (JobKind.PATH_B, JobStatus.PENDING, True, False, "candidate"),
])
def test_pending_requires_matching_live_lab_soak(kind, status, lab, same_class, expected):
    store = new_seeded_store()
    tenant = MARKETPLACE_TENANT_ID
    entry = store.catalog_for(tenant)[CATALOG_LLAMA_8B].model_copy(update={"certified": False})
    store.catalog_for(tenant)[entry.id] = entry
    device = store.devices_for(tenant)[FYBER_AGX_DEVICE_ID].model_copy(
        update={"lab": lab, "class_id": entry.class_id if same_class else "other"}
    )
    store.devices_for(tenant)[device.id] = device
    job = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
                  catalog_id=entry.id, kind=kind, status=status, created_at=datetime.now(UTC))
    store.jobs_for(tenant)[job.id] = job
    pending = pending_soak_catalog_ids(store, tenant)
    assert catalog_certification_state(entry, pending) == expected
    assert catalog_certification_state(entry.model_copy(update={"certified": True}), pending) == "certified"
    assert entry.certified is False


@pytest.mark.parametrize("state", list(PathBState))
@pytest.mark.parametrize("draining", [False, True])
def test_host_projections_preserve_drain_and_path_b_state(state, draining):
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID].model_copy(
        update={
            "enrolled": True,
            "path_b_state": state,
            "owner_close_requested_at": datetime.now(UTC) if draining else None,
        }
    )
    row = device.to_host_status()
    assert row.path_b_state == state
    assert row.sell_state == ("draining" if draining else device.sell_state)
    assert "owner_close_requested_at" not in row.model_dump()
    renter = to_renter_host(device)
    assert renter.certified is (state is PathBState.GREEN)
    assert "owner_close_requested_at" not in renter.model_dump()
    assert "path_b_state" not in renter.model_dump()


@pytest.mark.parametrize("certified,pending,expected", [(True, True, "certified"), (False, True, "soak_pending"), (False, False, "candidate")])
@pytest.mark.asyncio
async def test_catalog_routes_expose_plane_state(http_client, tenant_headers, app, certified, pending, expected):
    store = app.state.hm_store
    tenant = MARKETPLACE_TENANT_ID
    entry = store.catalog_for(tenant)[CATALOG_LLAMA_8B]
    store.catalog_for(tenant)[entry.id] = entry.model_copy(update={"certified": certified})
    if pending:
        device = store.devices_for(tenant)[FYBER_AGX_DEVICE_ID].model_copy(
            update={"lab": True, "class_id": entry.class_id}
        )
        store.devices_for(tenant)[device.id] = device
        job = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
                      catalog_id=entry.id, kind=JobKind.PATH_B, created_at=datetime.now(UTC))
        store.jobs_for(tenant)[job.id] = job
    for path in ("/catalog", "/renter/catalog"):
        response = await http_client.get("/api/v1/hypermesh" + path, headers=tenant_headers)
        assert response.status_code == 200, response.text
        if not certified:
            assert all(row["id"] != entry.id for row in response.json())
            assert catalog_certification_state(entry, pending_soak_catalog_ids(store, tenant)) == expected
            continue
        row = next(row for row in response.json() if row["id"] == entry.id)
        assert row["certification_state"] == expected
    assert "certification_state" not in store.catalog_for(tenant)[entry.id].model_dump()
