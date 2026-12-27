import pytest
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME, runtime_image_ok
from hypermesh_service.seed import (
    CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID, LLAMA_8B_HASH, LLAMA_8B_SOURCE,
    _backfill_llama_8b_qualification,
)
from hypermesh_service.store import new_seeded_store

pytestmark = pytest.mark.production_seed

def test_pins_survive_restart_without_granting_certification():
    persist = MemoryPersistSession()
    for _ in range(2):
        row = new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
        assert row.file_hash == LLAMA_8B_HASH
        assert row.onboarding_source_ref == LLAMA_8B_SOURCE
        assert row.runtime == "nvidia"
        assert row.advertised_context == 16384
        assert not row.certified
        assert row.tokens_per_sec is None

def test_legacy_measurement_hash_is_normalized():
    catalog = new_seeded_store().catalog_for(MARKETPLACE_TENANT_ID)
    catalog[CATALOG_LLAMA_8B] = catalog[CATALOG_LLAMA_8B].model_copy(update={
        "file_hash": LLAMA_8B_HASH.removeprefix("sha256:"),
        "runtime": None, "advertised_context": None, "onboarding_source_ref": None,
    })
    _backfill_llama_8b_qualification(catalog)
    assert catalog[CATALOG_LLAMA_8B].file_hash == LLAMA_8B_HASH
    assert catalog[CATALOG_LLAMA_8B].onboarding_source_ref == LLAMA_8B_SOURCE

@pytest.mark.parametrize("field,value", [
    ("file_hash", "sha256:" + "a" * 64), ("advertised_context", 8192),
    ("runtime", "other"), ("onboarding_source_ref", "operator-source"),
    ("size_bytes", 123), ("image_ref", "operator-image"),
])
def test_conflicting_operator_pins_are_preserved_as_a_group(field, value):
    persist = MemoryPersistSession()
    catalog = new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)
    before = catalog[CATALOG_LLAMA_8B].model_copy(update={"runtime": None, field: value})
    catalog[CATALOG_LLAMA_8B] = before
    _backfill_llama_8b_qualification(catalog)
    assert catalog[CATALOG_LLAMA_8B] == before
    restarted = new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)
    assert restarted[CATALOG_LLAMA_8B] == before


def test_seeded_model_pins_form_a_qualification_manifest():
    import uuid
    from types import SimpleNamespace
    from hypermesh_service.persist import _sql_row, _catalog_from_row, dump_for_persist
    from hypermesh_service.lab_qualification import qualification_manifest
    row = new_seeded_store().catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    persisted = _sql_row("catalog", dump_for_persist(row))
    assert persisted["onboarding_source_ref"] == LLAMA_8B_SOURCE
    restored = _catalog_from_row({**persisted, "id": persisted["catalog_id"]})
    assert restored.onboarding_source_ref == LLAMA_8B_SOURCE
    entry = SimpleNamespace(**persisted)
    device = SimpleNamespace(class_id="agx-large", host_name="new-host",
        hardware_shape_signature="sha256:" + "a" * 64, observed_environment_hash="sha256:" + "b" * 64)
    manifest = qualification_manifest(entry, device, uuid.uuid4(), "pack-v1", "automatic-first-baseline")
    from hypermesh_service.runtime_images import stored_image_to_wire

    assert manifest["image_digest"] == SEEDED_LLAMA_RUNTIME
    wire = stored_image_to_wire(manifest)
    assert wire["image_ref"] == SEEDED_LLAMA_RUNTIME
    assert "image_digest" not in wire
    assert manifest["image_digest"] == SEEDED_LLAMA_RUNTIME
    assert manifest["source_ref"] == LLAMA_8B_SOURCE
    assert manifest["hardware_shape_signature"] == device.hardware_shape_signature
    assert manifest["environment_hash"] == device.observed_environment_hash
    assert manifest["context_tokens"] == 16384
    assert manifest["decode_tok_s"] == 0
    assert len(manifest["measurement_ids"]) == 3


def test_nx_has_its_own_pinned_uncertified_catalog_without_relabeling_agx():
    from hypermesh_service.seed import CATALOG_LLAMA_8B_NX
    from hypermesh_service.core_suite import resolve_core_suite
    from hypermesh_service.persist import _sql_row, _catalog_from_row, dump_for_persist
    from hypermesh_service.lab_qualification import qualification_manifest
    from types import SimpleNamespace
    import uuid
    persist = MemoryPersistSession()
    for _ in range(2):
        catalog = new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)
        agx, nx = catalog[CATALOG_LLAMA_8B], catalog[CATALOG_LLAMA_8B_NX]
        assert agx.class_id == "agx-large" and nx.class_id == "nx-volume"
        assert agx.id != nx.id and nx.file_hash == agx.file_hash == LLAMA_8B_HASH
        assert nx.onboarding_source_ref == agx.onboarding_source_ref == LLAMA_8B_SOURCE
        assert not nx.certified and nx.tokens_per_sec is None
        assert resolve_core_suite("nx-volume") == ("pack-v1", nx.id)
        payload = _sql_row("catalog", dump_for_persist(nx))
        entry = SimpleNamespace(**payload)
        device = SimpleNamespace(class_id="nx-volume", host_name="J4012-1",
            hardware_shape_signature="sha256:" + "c" * 64, observed_environment_hash="sha256:" + "d" * 64)
        manifest = qualification_manifest(entry, device, uuid.uuid4(), "pack-v1", "automatic-first-baseline")
        assert manifest["hardware_shape_signature"] == device.hardware_shape_signature
        assert manifest["environment_hash"] == device.observed_environment_hash
        assert manifest["class_id"] == "nx-volume" and manifest["catalog_id"] == nx.id
        assert manifest["decode_tok_s"] == 0 and len(manifest["measurement_ids"]) == 3


def test_nx_operator_pin_conflicts_are_not_backfilled_or_certified():
    from hypermesh_service.seed import CATALOG_LLAMA_8B_NX
    persist = MemoryPersistSession()
    catalog = new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)
    before = catalog[CATALOG_LLAMA_8B_NX].model_copy(update={"onboarding_source_ref":"operator-source","runtime":None})
    catalog[before.id] = before
    assert new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)[before.id] == before

@pytest.mark.parametrize("catalog_id", [CATALOG_LLAMA_8B, "llama-3.1-8b-q4-nx"])
def test_existing_seed_runtime_fixes_forward_on_restart(catalog_id, monkeypatch):
    monkeypatch.setenv("HYPERMESH_DEPLOYMENT_TIER", "test")
    persist = MemoryPersistSession()
    catalog = new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)
    prior = catalog[catalog_id].model_copy(update={"image_ref": "ghcr.io/hyperme-sh/llama-runtime@sha256:" + "a" * 64})
    catalog[catalog_id] = prior
    assert not runtime_image_ok(prior.image_ref)
    for _ in range(2):
        restarted = new_seeded_store(persist).catalog_for(MARKETPLACE_TENANT_ID)[catalog_id]
        assert restarted == prior.model_copy(update={"image_ref": SEEDED_LLAMA_RUNTIME})
        assert runtime_image_ok(restarted.image_ref)
