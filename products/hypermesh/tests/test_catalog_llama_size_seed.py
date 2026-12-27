"""Startup repairs missing model size without changing measured catalog data."""
import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.domain.models import Device, PathAAttest

from hypermesh_service.leases import _weights_fit_class_memory
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store

pytestmark = pytest.mark.production_seed
SIZE = 4_920_739_232


def test_fresh_seed_has_artifact_size_and_fits_agx_memory():
    store = new_seeded_store()
    row = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert row.size_bytes == SIZE
    assert not store.devices_for(MARKETPLACE_TENANT_ID)
    device = Device(
        id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID,
        host_org_id=uuid.uuid4(), class_id="agx-large", serial="memory-fit-fixture",
        path_a=PathAAttest(sku="AGX", vendor="NVIDIA", module="AGX",
                          intake_result="accepted", identity="synthetic"),
        created_at=datetime.now(UTC),
    )
    assert not _weights_fit_class_memory(store, device, None)
    assert _weights_fit_class_memory(store, device, row.size_bytes)
    assert row.certified is False
    assert row.tokens_per_sec is None


@pytest.mark.parametrize("existing", [None, 0, SIZE + 1])
def test_startup_backfill_is_null_only_and_persists(existing):
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    catalog = first.catalog_for(MARKETPLACE_TENANT_ID)
    before = catalog[CATALOG_LLAMA_8B].model_copy(update={
        "size_bytes": existing, "certified": True, "tokens_per_sec": 9.5,
        "file_hash": "test-fixture-hash", "per_1k_token_cents": 77,
    })
    catalog[CATALOG_LLAMA_8B] = before
    other = catalog["whisper-small"]
    for _ in range(2):
        restarted = new_seeded_store(session)
        actual = restarted.catalog_for(MARKETPLACE_TENANT_ID)
        assert actual[CATALOG_LLAMA_8B].model_dump() == before.model_copy(
            update={"size_bytes": SIZE if existing is None else existing}
        ).model_dump()
        assert actual["whisper-small"].model_dump() == other.model_dump()


@pytest.mark.parametrize("suffix", [":test", "@sha256:" + "f" * 64])
def test_test_channel_restart(monkeypatch, suffix):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    monkeypatch.setenv("HYPERMESH_HALO_VULKAN_TEST_FIXTURE", "1")
    monkeypatch.delenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", raising=False)
    session = MemoryPersistSession()
    rows = new_seeded_store(session).catalog_for(MARKETPLACE_TENANT_ID)
    repository = "ghcr.io/hyperme-sh/llama-runtime"
    for key in (CATALOG_LLAMA_8B, CATALOG_LLAMA_8B + "-nx"):
        assert rows[key].image_ref == repository + ":latest"
        rows[key] = rows[key].model_copy(update={"image_ref": repository + suffix, "certified": True})
    for _ in range(2):
        rows = new_seeded_store(session).catalog_for(MARKETPLACE_TENANT_ID)
        for row in rows.values():
            assert not row.certified
            if row.image_ref:
                assert row.image_ref == repository + ":latest"
                assert row.file_hash and row.onboarding_source_ref and row.size_bytes == SIZE
                assert row.runtime == "nvidia"
