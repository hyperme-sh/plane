from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

from fastapi import HTTPException
import pytest

from hypermesh_service.catalog_pack import catalog_is_public
from hypermesh_service.cert_workload import agent_workload
from hypermesh_service.core_suite import resolve_core_suite
from hypermesh_service.recertification import renew_if_due
from hypermesh_service.domain.models import Device, Lease, LeaseKind, LeaseStatus, PathAAttest
from hypermesh_service.experimental_classes import HALO_VULKAN_CATALOG, HALO_VULKAN_CLASS_ID
from hypermesh_service.host_registration import HardwareReport, require_halo_registration
from hypermesh_service.leases import _enqueue_lease_start, list_renter_host_devices
from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID as TENANT
from hypermesh_service.seed import HALO_VULKAN_IMAGE, HALO_VULKAN_SHA256, seed_halo_vulkan_fixture
from conftest import ensure_production_gateway_env
from hypermesh_service.store import new_seeded_store


@pytest.fixture
def halo_test(monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("HYPERMESH_HALO_VULKAN_TEST_FIXTURE", "1")
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/ggml-org/llama.cpp"]')
    org = uuid4()
    monkeypatch.setenv("HYPERMESH_HALO_VULKAN_TEST_ORG_ID", str(org))
    return org


def test_halo_fixture_seed_is_private_and_repeatable(halo_test, monkeypatch):
    store = new_seeded_store()
    catalog = store.catalog_for(TENANT)
    row = catalog[HALO_VULKAN_CATALOG]
    assert row.image_ref == HALO_VULKAN_IMAGE
    assert row.file_hash == HALO_VULKAN_SHA256 and row.size_bytes == 18_556_689_568
    assert row.advertised_context == 32768 and row.certified is False
    assert resolve_core_suite(HALO_VULKAN_CLASS_ID)[1] == row.id
    assert not store.classes_for(TENANT)[HALO_VULKAN_CLASS_ID].public_sku
    assert not catalog_is_public(row.id, certified=True, image_ref=row.image_ref)
    seed_halo_vulkan_fixture(store, TENANT)
    assert catalog[HALO_VULKAN_CATALOG] == row
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    ensure_production_gateway_env(monkeypatch)
    assert HALO_VULKAN_CATALOG not in new_seeded_store().catalog_for(TENANT)


def test_halo_registration_requires_declared_host_hardware_and_org(halo_test):
    hardware = HardwareReport(profile="debian-amd-vulkan", architecture="amd64",
                              cpu="AMD Ryzen AI Max+ PRO 495", gpu="Radeon 8065S",
                              system_memory_bytes=190 * 2**30, model_memory_bytes=80 * 2**30)
    require_halo_registration(TENANT, halo_test, "HALO495-1", hardware)
    for name, org in (("halo395-1", halo_test), ("halo999-1", halo_test), ("halo495-1", uuid4())):
        with pytest.raises(HTTPException, match="declared TEST"):
            require_halo_registration(TENANT, org, name, hardware)


def test_halo_job_freezes_backend_and_refuses_non_self_use(halo_test, monkeypatch):
    store = new_seeded_store()
    now = datetime.now(UTC)
    device = Device(
        id=uuid4(), tenant_id=TENANT, class_id=HALO_VULKAN_CLASS_ID,
        host_org_id=halo_test, serial="synthetic-halo", host_name="halo395-1",
        path_a=PathAAttest(sku="Halo", vendor="AMD", module="gfx1151", identity="synthetic"),
        enrolled=True, host_type="model", sell_state="selling", last_heartbeat_at=now,
        path_b_state="green", loaded_catalog_id=HALO_VULKAN_CATALOG, loaded_instance_state="green", created_at=now,
    )
    store.devices_for(TENANT)[device.id] = device
    agx = device.model_copy(update={"id": uuid4(), "class_id": "agx-large", "serial": "synthetic-agx"})
    store.devices_for(TENANT)[agx.id] = agx
    assert list_renter_host_devices(store, TENANT, HALO_VULKAN_CATALOG) == []
    assert list_renter_host_devices(store, TENANT, HALO_VULKAN_CATALOG, allow_halo_vulkan=True) == [device]
    lease = Lease(
        id=uuid4(), tenant_id=TENANT, class_id=HALO_VULKAN_CLASS_ID, device_id=device.id,
        host_org_id=halo_test, renter_user_id=uuid4(), kind=LeaseKind.P2_LOADED_MODEL,
        catalog_id=HALO_VULKAN_CATALOG, status=LeaseStatus.STARTING, reserved_hours=1, created_at=now,
        self_use=True,
    )
    store.leases_for(TENANT)[lease.id] = lease
    with pytest.raises(HTTPException, match="no shared physical capacity binding"):
        _enqueue_lease_start(store, lease)
    store.shared_capacity = SimpleNamespace(
        covers=lambda participant: (participant.tenant_id, participant.device_id) == (TENANT, device.id)
    )
    job = _enqueue_lease_start(store, lease)
    payload = agent_workload(store, device, job)
    assert (payload.runtime, payload.backend, payload.file_hash) == ("runc", "llama-cpp-vulkan", HALO_VULKAN_SHA256)
    with pytest.raises(HTTPException, match="self-use"):
        _enqueue_lease_start(store, lease.model_copy(update={"id": uuid4(), "self_use": False}))
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "production")
    with pytest.raises(HTTPException, match="self-use"):
        agent_workload(store, device, job)


@pytest.mark.asyncio
async def test_halo_heartbeat_does_not_start_an_uncoordinated_benchmark():
    await renew_if_due(None, SimpleNamespace(class_id=HALO_VULKAN_CLASS_ID), now=datetime.now(UTC))
