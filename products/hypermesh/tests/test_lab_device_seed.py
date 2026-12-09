"""Production seed never invents, promotes or revives physical hosts."""
import pytest
from hypermesh_service.seed import MARKETPLACE_TENANT_ID, seed_marketplace
from hypermesh_service.store import new_seeded_store

@pytest.mark.production_seed
def test_seed_has_no_physical_inventory():
    store = new_seeded_store()
    assert not store.devices_for(MARKETPLACE_TENANT_ID)
    seed_marketplace(store)
    assert not store.devices_for(MARKETPLACE_TENANT_ID)
