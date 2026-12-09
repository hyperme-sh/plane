from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID, LIVE_FYBER_AGX64_DEVICE_ID, LIVE_FYBER_AGX64_SERIAL
"""Signed-result import. hypermesh-bench publishes no signature scheme."""


import hashlib
import json
import logging
from datetime import UTC, datetime

import pytest

from hypermesh_service import bench_import
from hypermesh_service.bench_import import (
    PUBLISHED_COMMIT,
    PUBLISHED_PATH,
    PUBLISHED_REPO,
    PUBLISHED_SHA256,
    BenchImportError,
    import_bench_result,
    pinned_bench_bytes,
)
from hypermesh_service.domain.models import PathBState
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.store import new_seeded_store


@pytest.fixture(autouse=True)
def redacted_bench_source(monkeypatch):
    # The packaged example redacts operator paths. Pin its bytes under a
    # separate fixture revision so it cannot attest to the upstream result.
    monkeypatch.setattr(bench_import, "PUBLISHED_COMMIT", "b" * 40)
    monkeypatch.setattr(bench_import, "PUBLISHED_SHA256", hashlib.sha256(pinned_bench_bytes()).hexdigest())


def test_redacted_copy_cannot_claim_upstream_provenance(monkeypatch):
    monkeypatch.setattr(bench_import, "PUBLISHED_COMMIT", PUBLISHED_COMMIT)
    monkeypatch.setattr(bench_import, "PUBLISHED_SHA256", PUBLISHED_SHA256)
    with pytest.raises(BenchImportError, match="do not match"):
        _import(_store_with_live_box(), pinned_bench_bytes(), source_commit=PUBLISHED_COMMIT)


def _store_with_live_box():
    store = new_seeded_store()
    devices = store.devices_for(MARKETPLACE_TENANT_ID)
    placeholder = devices[FYBER_AGX_DEVICE_ID]
    devices[LIVE_FYBER_AGX64_DEVICE_ID] = placeholder.model_copy(
        update={
            "id": LIVE_FYBER_AGX64_DEVICE_ID,
            "serial": LIVE_FYBER_AGX64_SERIAL,
            "created_at": datetime(2026, 1, 1, tzinfo=UTC),
            "lab": False,
            "enrolled": True,
            "path_b_state": PathBState.UNCERTIFIED,
        }
    )
    return store


def _import(store, raw: bytes, **kwargs):
    return import_bench_result(
        store,
        raw,
        source_repo=kwargs.get("source_repo", PUBLISHED_REPO),
        source_commit=kwargs.get("source_commit", bench_import.PUBLISHED_COMMIT),
        source_path=kwargs.get("source_path", PUBLISHED_PATH),
        device_id=LIVE_FYBER_AGX64_DEVICE_ID,
    )


def test_published_file_records_historical_rate_and_digest() -> None:
    store = _store_with_live_box()
    raw = pinned_bench_bytes()
    row = _import(store, raw)
    assert row.device_id == LIVE_FYBER_AGX64_DEVICE_ID
    assert row.catalog_id == CATALOG_LLAMA_8B
    assert row.decode_tok_s == 8.27
    assert row.sustained is True
    assert row.image_ref == json.loads(raw)["image"]["ref"]
    assert row.host_version == "0.5.0"
    assert row.source_repo == PUBLISHED_REPO
    assert row.source_commit == bench_import.PUBLISHED_COMMIT
    assert row.source_path == PUBLISHED_PATH
    assert row.content_sha256 == hashlib.sha256(raw).hexdigest()
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert catalog.tokens_per_sec is None
    assert catalog.image_ref == SEEDED_LLAMA_RUNTIME
    assert catalog.certified is False


def test_reimport_is_a_noop() -> None:
    store = _store_with_live_box()
    raw = pinned_bench_bytes()
    first = _import(store, raw)
    second = _import(store, raw)
    assert second.id == first.id
    assert len(store.scorecards_for(MARKETPLACE_TENANT_ID)) == 1
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec is None


def test_same_sha256_with_a_different_path_is_a_noop() -> None:
    store = _store_with_live_box()
    raw = pinned_bench_bytes()
    first = _import(store, raw)
    second = _import(store, raw, source_path="results/other/copy.json")
    assert second.id == first.id
    assert len(store.scorecards_for(MARKETPLACE_TENANT_ID)) == 1


def test_tampered_published_bytes_are_rejected() -> None:
    store = _store_with_live_box()
    body = json.loads(pinned_bench_bytes())
    body["summary"]["decode_tok_s_median"] = 100.0
    raw = json.dumps(body).encode()
    with pytest.raises(BenchImportError, match="do not match"):
        _import(store, raw)
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec is None


def test_claimed_signature_is_rejected() -> None:
    store = _store_with_live_box()
    body = json.loads(pinned_bench_bytes())
    body["signature"] = "not-a-real-signature"
    raw = json.dumps(body).encode()
    with pytest.raises(BenchImportError, match="no key"):
        _import(
            store,
            raw,
            source_commit="0" * 40,
            source_path="results/other.json",
        )
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec is None


def _import_lines(caplog: pytest.LogCaptureFixture) -> int:
    return sum(
        1 for record in caplog.records if record.message.startswith("imported bench scorecard ")
    )


@pytest.mark.production_seed
def test_startup_does_not_import_physical_bench():
    store = new_seeded_store()
    assert not store.devices_for(MARKETPLACE_TENANT_ID)
    assert not store.scorecards_for(MARKETPLACE_TENANT_ID)
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec is None


def test_inventory_host_can_import_history_without_certifying_it():
    from hypermesh_service.recertification import scorecard_fresh
    from hypermesh_service.store import HypermeshStore
    store = _store_with_live_box()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[LIVE_FYBER_AGX64_DEVICE_ID]
    observed = "sha256:" + "a" * 64
    device = device.model_copy(update={"observed_environment_hash": observed})
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device
    row = _import(store, pinned_bench_bytes())
    assert row.environment_hash is None and row.certification_job_id is None
    assert row.certification_fresh is False
    current = store.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    assert current.last_path_b_at == device.last_path_b_at
    assert current.certified_environment_hash is None
    assert current.path_b_state is PathBState.UNCERTIFIED
    restored = HypermeshStore(store._persist)
    imported = restored.scorecards_for(MARKETPLACE_TENANT_ID)[row.id]
    assert scorecard_fresh(restored.devices_for(MARKETPLACE_TENANT_ID)[device.id], imported) is False
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].certified is False
