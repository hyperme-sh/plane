from datetime import UTC, datetime
from host_fixture import FYBER_AGX_DEVICE_ID
from hypermesh_service.domain.models import DeviceHealth
from hypermesh_service.seed import MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B
from hypermesh_service.store import new_seeded_store
from hypermesh_service.leases import _catalog_fit_failure


def test_host_quota_refuses_offer_before_payment():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID].model_copy(update={"loaded_catalog_id":None})
    health = DeviceHealth(device_id=device.id, tenant_id=device.tenant_id, received_at=datetime.now(UTC),
        disk_free_bytes=1000*2**30, model_cache_available_bytes=1)
    store.device_health_for(device.tenant_id)[device.id] = health
    assert _catalog_fit_failure(store, device, CATALOG_LLAMA_8B) == "model_cache_quota_insufficient"
    store.device_health_for(device.tenant_id)[device.id] = health.model_copy(update={"model_cache_available_bytes":100*2**30})
    assert _catalog_fit_failure(store, device, CATALOG_LLAMA_8B) is None


def test_pinned_cached_artifact_needs_no_additional_quota():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    catalog = store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B]
    store.device_health_for(device.tenant_id)[device.id] = DeviceHealth(
        device_id=device.id, tenant_id=device.tenant_id, received_at=datetime.now(UTC),
        disk_free_bytes=0, model_cache_available_bytes=0, model_cache_hashes=[catalog.file_hash])
    assert _catalog_fit_failure(store, device, CATALOG_LLAMA_8B) is None
