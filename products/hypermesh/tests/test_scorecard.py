from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Certification benches the pack and tags the catalog. No operator pin."""


import pytest

from hypermesh_service.catalog_pack import CATALOG_PACK
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME

from conftest import agent_headers, enroll_seed_secret

PIN = "ghcr.io/hyperme-sh/llama-runtime:fixture"


@pytest.fixture(autouse=True)
def approved_runtime_repository(monkeypatch):
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/hyperme-sh/llama-runtime"]')


@pytest.mark.asyncio
async def test_enroll_queues_certification(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200, pulled.text
    assert pulled.json()["kind"] == "path_b"


@pytest.mark.asyncio
async def test_pack_rows_stay_off_the_public_catalog_until_the_bench_tags_them(
    http_client, tenant_headers
):
    catalog = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    assert catalog.status_code == 200
    ids = {row["id"] for row in catalog.json()}
    assert CATALOG_LLAMA_8B in ids
    pack_ids = {row[0] for row in CATALOG_PACK}
    assert ids.isdisjoint(pack_ids)
    llama = next(row for row in catalog.json() if row["id"] == CATALOG_LLAMA_8B)
    assert llama["image_ref"] == SEEDED_LLAMA_RUNTIME
    assert llama["tokens_per_sec"] is None
    assert llama["certified"] is False


@pytest.mark.asyncio
async def test_cert_bench_tags_the_catalog_row(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200
    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{pulled.json()['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": "sha256:host-image"},
    )
    assert result.status_code == 200, result.text

    bare = await http_client.post(
        "/api/v1/hypermesh/agent/scorecard",
        headers=headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "catalog_id": CATALOG_LLAMA_8B,
            "image_hash": "sha256:host-image",
            "runtime": "nvidia",
            "prompt_pack": "pack-v1",
            "image_ref": "sha256:" + ("ab" * 32),
            "sample_ms": 800,
            "decode_tok_s": 12.5,
            "sustained": False,
        },
    )
    assert bare.status_code == 200, bare.text
    still = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    llama = next(row for row in still.json() if row["id"] == CATALOG_LLAMA_8B)
    assert llama["certified"] is False
    assert llama["image_ref"] == SEEDED_LLAMA_RUNTIME

    tagged = await http_client.post(
        "/api/v1/hypermesh/agent/scorecard",
        headers=headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "catalog_id": CATALOG_LLAMA_8B,
            "image_hash": "sha256:host-image",
            "runtime": "nvidia",
            "prompt_pack": "pack-v1",
            "image_ref": PIN,
            "sample_ms": 800,
            "decode_tok_s": 12.5,
            "sustained": False,
        },
    )
    assert tagged.status_code == 200, tagged.text
    assert "ready" not in tagged.text
    body = tagged.json()
    assert body["decode_tok_s"] == 12.5
    assert body["image_ref"] == PIN

    catalog = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    llama = next(row for row in catalog.json() if row["id"] == CATALOG_LLAMA_8B)
    assert llama["image_ref"] == SEEDED_LLAMA_RUNTIME
    assert llama["certified"] is True
    # sustained=false is a peak. It must not become the catalog rate.
    assert llama["tokens_per_sec"] is None

    skipped = await http_client.post(
        "/api/v1/hypermesh/agent/scorecard",
        headers=headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "catalog_id": CATALOG_LLAMA_8B,
            "image_hash": "sha256:host-image",
            "runtime": "nvidia",
            "prompt_pack": "pack-v1",
            "image_ref": "ghcr.io/hyperme-sh/llama-runtime:other-fixture",
            "sustained": False,
        },
    )
    assert skipped.status_code == 200, skipped.text
    after_skip = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    llama = next(row for row in after_skip.json() if row["id"] == CATALOG_LLAMA_8B)
    assert llama["image_ref"] == SEEDED_LLAMA_RUNTIME
    assert llama["tokens_per_sec"] is None

    wrong_class = await http_client.post(
        "/api/v1/hypermesh/agent/scorecard",
        headers=headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "catalog_id": "whisper-small",
            "image_hash": "sha256:host-image",
            "runtime": "nvidia",
            "image_ref": PIN,
            "sample_ms": 800,
            "decode_tok_s": 12.5,
        },
    )
    assert wrong_class.status_code == 422


@pytest.mark.parametrize(
    ("sustained", "decode_tok_s"),
    [
        (False, 12.5),
        (True, 0),
        (True, -3.5),
        (True, float("nan")),
        (True, float("inf")),
        (True, float("-inf")),
    ],
)
@pytest.mark.parametrize("prior", [None, 8.27])
def test_bad_bench_does_not_change_catalog_tokens_per_sec(sustained, decode_tok_s, prior):
    """A peak or a non-rate must leave the catalog tokens_per_sec where it was."""

    from hypermesh_service.scorecard import record_scorecard
    from hypermesh_service.store import new_seeded_store

    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    if prior is not None:
        record_scorecard(
            store,
            MARKETPLACE_TENANT_ID,
            device,
            catalog_id=CATALOG_LLAMA_8B,
            image_hash="sha256:host-image",
            runtime="nvidia",
            prompt_pack="pack-v1",
            sample_ms=800,
            decode_tok_s=prior,
            sustained=True,
            thermal_c=61.0,
            image_ref=SEEDED_LLAMA_RUNTIME,
        )
        assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec == prior

    record_scorecard(
        store,
        MARKETPLACE_TENANT_ID,
        device,
        catalog_id=CATALOG_LLAMA_8B,
        image_hash="sha256:host-image",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=decode_tok_s,
        sustained=sustained,
        thermal_c=61.0,
        image_ref=SEEDED_LLAMA_RUNTIME,
    )
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec == prior


def test_record_scorecard_writes_catalog_tokens_per_sec():
    """Bench write-back is the durable tokens_per_sec source on the catalog row."""

    from hypermesh_service.scorecard import record_scorecard
    from hypermesh_service.store import new_seeded_store

    store = new_seeded_store()
    before = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert before.tokens_per_sec is None
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    record_scorecard(
        store,
        MARKETPLACE_TENANT_ID,
        device,
        catalog_id=CATALOG_LLAMA_8B,
        image_hash="sha256:host-image",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=12.5,
        sustained=True,
        thermal_c=61.0,
        image_ref=SEEDED_LLAMA_RUNTIME,
    )
    after = store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B]
    assert after.tokens_per_sec == 12.5
    assert after.certified is True
    assert after.image_ref == SEEDED_LLAMA_RUNTIME


def test_latest_sustained_scorecard_wins_and_an_older_one_does_not():
    import uuid
    from datetime import UTC, datetime, timedelta

    from hypermesh_service.scorecard import record_scorecard
    from hypermesh_service.store import new_seeded_store

    store = new_seeded_store()
    devices = store.devices_for(MARKETPLACE_TENANT_ID)
    first = devices[FYBER_AGX_DEVICE_ID]
    second_id = uuid.uuid4()
    devices[second_id] = first.model_copy(update={"id": second_id, "serial": "AGX-LATER"})
    start = datetime(2026, 9, 24, 12, 0, tzinfo=UTC)
    record_scorecard(
        store,
        MARKETPLACE_TENANT_ID,
        first,
        catalog_id=CATALOG_LLAMA_8B,
        image_hash="sha256:host-image",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=8.27,
        sustained=True,
        thermal_c=61.0,
        image_ref=SEEDED_LLAMA_RUNTIME,
        recorded_at=start,
    )
    record_scorecard(
        store,
        MARKETPLACE_TENANT_ID,
        devices[second_id],
        catalog_id=CATALOG_LLAMA_8B,
        image_hash="sha256:host-image",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=9.5,
        sustained=True,
        thermal_c=61.0,
        image_ref=SEEDED_LLAMA_RUNTIME,
        recorded_at=start + timedelta(hours=1),
    )
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec == 9.5
    record_scorecard(
        store,
        MARKETPLACE_TENANT_ID,
        first,
        catalog_id=CATALOG_LLAMA_8B,
        image_hash="sha256:host-image",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=7.0,
        sustained=True,
        thermal_c=61.0,
        image_ref=SEEDED_LLAMA_RUNTIME,
        recorded_at=start - timedelta(hours=1),
    )
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec == 9.5


def test_digest_mismatch_does_not_change_catalog_tokens_per_sec():
    from hypermesh_service.scorecard import record_scorecard
    from hypermesh_service.store import new_seeded_store

    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    record_scorecard(
        store,
        MARKETPLACE_TENANT_ID,
        device,
        catalog_id=CATALOG_LLAMA_8B,
        image_hash="sha256:host-image",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=12.5,
        sustained=True,
        thermal_c=61.0,
        image_ref=PIN,
    )
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].tokens_per_sec is None
    assert (
        store.catalog_for(MARKETPLACE_TENANT_ID)[CATALOG_LLAMA_8B].image_ref
        == SEEDED_LLAMA_RUNTIME
    )


@pytest.mark.parametrize("reported", ["test", "other", "unapproved"])
def test_channel_scorecard_preserves_runtime_reference_and_model_hash(monkeypatch, reported):
    import json
    from hypermesh_service.scorecard import record_scorecard, latest_catalog_rate
    from hypermesh_service.store import new_seeded_store
    repository = "registry.example.com/runtime/model"
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", json.dumps([repository]))
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    catalog = store.catalog_for(MARKETPLACE_TENANT_ID)
    entry = catalog[CATALOG_LLAMA_8B]
    model_hash = "sha256:" + "a" * 64
    catalog[entry.id] = entry.model_copy(update={"image_ref": repository+":test",
        "file_hash": model_hash, "tokens_per_sec": None})
    image = repository + ":" + reported if reported != "unapproved" else "foreign.example/model:test"
    row = record_scorecard(store, MARKETPLACE_TENANT_ID, device,
        catalog_id=entry.id, image_hash=model_hash, runtime="nvidia", prompt_pack="pack-v1",
        sample_ms=1000, decode_tok_s=12.5, sustained=True, thermal_c=60,
        image_ref=image)
    expected = 12.5 if reported == "test" else None
    assert latest_catalog_rate(store, MARKETPLACE_TENANT_ID, entry.id) == expected
    assert catalog[entry.id].tokens_per_sec == expected
    assert catalog[entry.id].image_ref == repository+":test"
    assert catalog[entry.id].file_hash == row.image_hash == model_hash
    assert row.image_ref == (None if reported == "unapproved" else image)


@pytest.mark.asyncio
async def test_catalog_not_benchable_clears_when_a_pin_is_restored(http_client, app):
    catalog = app.state.hm_store.catalog_for(MARKETPLACE_TENANT_ID)
    original = catalog[CATALOG_LLAMA_8B]
    for key, row in list(catalog.items()):
        catalog[key] = row.model_copy(update={"file_hash": None})
    response = await http_client.get("/api/v1/hypermesh/catalog")
    assert response.status_code == 503
    assert response.json()["detail"] == "catalog not benchable"
    catalog[original.id] = original
    assert (await http_client.get("/api/v1/hypermesh/catalog")).status_code == 200
