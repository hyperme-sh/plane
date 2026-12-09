from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Lab soak queue on one ready lab host."""


import uuid
from datetime import UTC, datetime

import pytest
from fastapi import HTTPException

from hypermesh_service.domain.models import (
    JobKind,
    JobStatus,
    Lease,
    LeaseKind,
    LeaseStatus,
    PathBState,
)
from hypermesh_service.lab_queue import (
    NO_READY_LAB,
    ensure_catalog_stub,
    queue_lab_soak_for_class,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store


def _enroll_lab_green(store):
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert device.lab is True
    updated = device.model_copy(
        update={
            "enrolled": True,
            "path_b_state": PathBState.GREEN,
            }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID] = updated
    return updated


async def test_queue_lab_soak_picks_one_ready_lab_and_enqueues_pull_then_path_b():
    store = new_seeded_store()
    _enroll_lab_green(store)
    device, soak, pull = await queue_lab_soak_for_class(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="hf-bartowski-llama-8b-q4",
        artifact_name="Llama 3.1 8B Q4",
        file_hash="sha256:abc",
        quant="Q4_K_M",
        source_ref="bartowski/Llama-3.1-8B@main/model.gguf",
    )
    assert device.id == FYBER_AGX_DEVICE_ID
    assert soak.kind is JobKind.PATH_B
    assert soak.catalog_id == "hf-bartowski-llama-8b-q4"
    assert soak.status is JobStatus.PENDING
    assert pull is not None
    assert pull.kind is JobKind.LAB_PULL
    assert pull.catalog_id == soak.catalog_id
    assert pull.image_ref is None and pull.file_hash == "sha256:abc"
    assert pull.source_ref == "bartowski/Llama-3.1-8B@main/model.gguf"
    stub = store.catalog_for(MARKETPLACE_TENANT_ID)[soak.catalog_id]
    assert stub.file_hash == "sha256:abc"
    assert stub.certified is False
    assert stub.origin.value == "lab"
    assert stub.admission_id is None


async def test_queue_lab_soak_upload_carries_admission_id(monkeypatch):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["example.test/runtime"]')
    store = new_seeded_store()
    _enroll_lab_green(store)
    admission_id = uuid.uuid4()
    core=store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    store.catalog_for(MARKETPLACE_TENANT_ID)[core.id]=core.model_copy(update={
        "image_ref":"example.test/runtime:test","advertised_context":16384,"runtime":"nvidia"})
    _, soak, _ = await queue_lab_soak_for_class(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="upload-agx-large-test",
        file_hash="sha256:" + ("ab" * 32),
        source_ref="bartowski/model@"+"a"*40+"/model.gguf",size_bytes=100,
        admission_id=admission_id,
    )
    stub = store.catalog_for(MARKETPLACE_TENANT_ID)[soak.catalog_id]
    assert stub.admission_id == admission_id
    assert stub.origin.value == "lab"
    assert stub.certified is False


async def test_queue_lab_soak_skips_when_no_ready_lab():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID] = device.model_copy(
        update={"lab": False, "enrolled": True, "path_b_state": PathBState.GREEN}
    )
    with pytest.raises(HTTPException) as exc:
        await queue_lab_soak_for_class(
            store,
            tenant_id=MARKETPLACE_TENANT_ID,
            class_id="agx-large",
            catalog_id="x",
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == NO_READY_LAB


def test_ensure_catalog_stub_does_not_clobber_certified_hash():
    store = new_seeded_store()
    existing = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B] = existing.model_copy(
        update={"file_hash": "sha256:keep", "certified": True}
    )
    row = ensure_catalog_stub(
        store,
        MARKETPLACE_TENANT_ID,
        catalog_id=CATALOG_LLAMA_8B,
        class_id="agx-large",
        artifact_name="x",
        file_hash="sha256:new",
    )
    assert row.file_hash == "sha256:keep"
    assert row.certified is True


async def test_identical_queue_reuses_pending_jobs():
    store = new_seeded_store()
    _enroll_lab_green(store)
    _, soak1, pull1 = await queue_lab_soak_for_class(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="same-artifact",
        file_hash="sha256:1",
    )
    _, soak2, pull2 = await queue_lab_soak_for_class(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="same-artifact",
        file_hash="sha256:1",
    )
    assert soak1.id == soak2.id
    assert pull1 is not None and pull2 is not None
    assert pull1.id == pull2.id


def _live_lease(store, device_id: uuid.UUID) -> Lease:
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        device_id=device_id,
        reserved_hours=8,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


def _non_lab_sibling(store):
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    other = device.model_copy(
        update={
            "id": uuid.uuid4(),
            "serial": "RENTER-NOT-LAB",
            "lab": False,
            "enrolled": True,
            "path_b_state": PathBState.GREEN,
            }
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[other.id] = other
    return other


def _job_kinds(store) -> set[JobKind]:
    return {job.kind for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()}


async def test_active_lease_is_not_automatically_benched_or_preempted():
    store = new_seeded_store()
    _enroll_lab_green(store)
    _non_lab_sibling(store)
    _live_lease(store, FYBER_AGX_DEVICE_ID)
    with pytest.raises(HTTPException) as exc:
        await queue_lab_soak_for_class(
            store,
            tenant_id=MARKETPLACE_TENANT_ID,
            class_id="agx-large",
            catalog_id="hf-bartowski-llama-8b-q4",
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == NO_READY_LAB
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert JobKind.LEASE_STOP not in _job_kinds(store)
    assert JobKind.PATH_B not in _job_kinds(store)
    assert JobKind.LAB_PULL not in _job_kinds(store)


async def test_idle_lab_assignment_reserves_pull_and_soak_together():
    store = new_seeded_store()
    _enroll_lab_green(store)
    other = _non_lab_sibling(store)
    device, soak, pull = await queue_lab_soak_for_class(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id="hf-bartowski-llama-8b-q4",
        runtime="nvidia",
    )
    assert device.id == FYBER_AGX_DEVICE_ID
    assert device.id != other.id
    assert soak.kind is JobKind.PATH_B
    assert soak.catalog_id == "hf-bartowski-llama-8b-q4"
    assert pull is not None and pull.device_id == device.id
    persisted = store._persist.load_rows("jobs", MARKETPLACE_TENANT_ID)
    assert {str(pull.id), str(soak.id)} == set(persisted)
    with pytest.raises(HTTPException) as busy:
        await queue_lab_soak_for_class(
            store, tenant_id=MARKETPLACE_TENANT_ID, class_id="agx-large",
            catalog_id="another-catalog",
        )
    assert busy.value.status_code == 409
    assert {str(pull.id), str(soak.id)} == set(store._persist.load_rows("jobs", MARKETPLACE_TENANT_ID))
    assert JobKind.LEASE_STOP not in _job_kinds(store)
    assert all(job.device_id != other.id for job in store.jobs_for(MARKETPLACE_TENANT_ID).values())


async def test_non_lab_device_is_never_selected():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID] = device.model_copy(
        update={"lab": False, "enrolled": True, "path_b_state": PathBState.GREEN}
    )
    with pytest.raises(HTTPException) as exc:
        await queue_lab_soak_for_class(
            store,
            tenant_id=MARKETPLACE_TENANT_ID,
            class_id="agx-large",
            catalog_id="hf-x",
        )
    assert exc.value.status_code == 409
    assert list(store.jobs_for(MARKETPLACE_TENANT_ID).values()) == []
