"""Seed marketplace classes, catalogs and gateway; physical hosts enroll themselves."""

from __future__ import annotations

import os
from datetime import UTC, datetime

from hypermesh_service.platform_identity import MARKETPLACE_TENANT_ID, FYBER_TEST_GATEWAY_ID
from hypermesh_service.catalog_pack import CATALOG_PACK, CATALOG_LLAMA_8B_NX
from hypermesh_service.domain.models import (
    CatalogEntry,
    CatalogOrigin,
    FYBER_GATEWAY_NAME,
    HardwareClass,
    HardwareClassId,
    PlaneRole,
    GatewayRecord,
    THIN_SUITE_ID,
    hash_gateway_secret,
    new_gateway_secret,
    gateway_secret_prefix,
)

from hypermesh_service.experimental_classes import (
    DARWIN_LAB_CLASS_ID,
    HALO_VULKAN_CATALOG,
    HALO_VULKAN_CLASS_ID,
    HALO_VULKAN_PROFILE,
    experimental_enrollment_enabled,
    halo_vulkan_test_enabled,
)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME, runtime_image_ok


CATALOG_LLAMA_8B = "llama-3.1-8b-q4"
# Pinned GGUF artifact size supplied for the AGX64-1 gateway smoke.
LLAMA_8B_SIZE_BYTES = 4_920_739_232
_LEGACY_LLAMA_REPOSITORY = "ghcr.io/hyperme-sh/llama-runtime"

# Leftover alias. thin-v1 is the AGX host-class suite only.
STUB_SUITE_ID = THIN_SUITE_ID


# Artifact verified against the checked-in September AGX measurement and HF LFS.
LLAMA_8B_HASH = "sha256:7b064f5842bf9532c91456deda288a1b672397a54fa729aa665952863033557c"
LLAMA_8B_SOURCE = (
    "bartowski/Meta-Llama-3.1-8B-Instruct-GGUF@"
    "bf5b95e96dac0462e2a09145ec66cae9a3f12067/"
    "Meta-Llama-3.1-8B-Instruct-Q4_K_M.gguf"
)

def _backfill_llama_8b_qualification(catalog, catalog_id=CATALOG_LLAMA_8B, class_id=HardwareClassId.AGX_LARGE) -> None:
    """Complete compatible default pins, never mix them with another artifact."""
    row = catalog[catalog_id]
    pins = {
        "file_hash": LLAMA_8B_HASH,
        "onboarding_source_ref": LLAMA_8B_SOURCE,
        "size_bytes": LLAMA_8B_SIZE_BYTES,
        "runtime": "nvidia",
        "advertised_context": 16384,
        "image_ref": SEEDED_LLAMA_RUNTIME,
        "quant": "Q4_K_M",
        "format": "gguf",
    }
    if row.benchmark_revision or row.origin != CatalogOrigin.SEED or row.class_id != class_id:
        return
    image = row.image_ref or ""
    from hypermesh_service.experimental_classes import experimental_enrollment_enabled
    if experimental_enrollment_enabled() and (
        image == _LEGACY_LLAMA_REPOSITORY + ":test"
        or image.startswith(_LEGACY_LLAMA_REPOSITORY + "@sha256:")
    ):
        row = row.model_copy(update={
            "image_ref": SEEDED_LLAMA_RUNTIME, "certified": False, "tokens_per_sec": None,
        })
        catalog[catalog_id] = row
    for key, expected in pins.items():
        current = getattr(row, key)
        if key == "file_hash" and current == LLAMA_8B_HASH.removeprefix("sha256:"):
            continue
        if current is not None and current != expected:
            return
    updates = {key: value for key, value in pins.items() if getattr(row, key) is None}
    if row.file_hash == LLAMA_8B_HASH.removeprefix("sha256:"):
        updates["file_hash"] = LLAMA_8B_HASH
    if updates:
        catalog[catalog_id] = row.model_copy(update=updates)


def _seed_gateway_secret() -> str:
    return os.environ.get("HYPERMESH_GATEWAY_SERVICE_SECRET") or new_gateway_secret()


def _backfill_llama_8b_size_bytes(catalog) -> None:
    """Fill missing artifact size without replacing an existing measurement."""
    row = catalog[CATALOG_LLAMA_8B]
    if row.origin != CatalogOrigin.SEED or row.class_id != HardwareClassId.AGX_LARGE or row.size_bytes is not None:
        return
    catalog[CATALOG_LLAMA_8B] = row.model_copy(
        update={"size_bytes": LLAMA_8B_SIZE_BYTES}
    )


HALO_VULKAN_IMAGE = "ghcr.io/ggml-org/llama.cpp:server-vulkan"
HALO_VULKAN_SOURCE = (
    "unsloth/Qwen3-Coder-30B-A3B-Instruct-GGUF@"
    "b17cb02dd882d5b6ab62fc777ad2995f19668350/"
    "Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf"
)
HALO_VULKAN_SHA256 = "sha256:fadc3e5f8d42bf7e894a785b05082e47daee4df26680389817e2093056f088ad"


def seed_halo_vulkan_fixture(store, tenant_id) -> None:
    if not halo_vulkan_test_enabled():
        return
    if not runtime_image_ok(HALO_VULKAN_IMAGE):
        return
    image = HALO_VULKAN_IMAGE
    classes = store.classes_for(tenant_id)
    if HALO_VULKAN_CLASS_ID not in classes:
        classes[HALO_VULKAN_CLASS_ID] = HardwareClass(
            id=HALO_VULKAN_CLASS_ID, tenant_id=tenant_id, vendor="AMD",
            sku="Ryzen AI Max Halo (TEST)", module="gfx1151", memory_gb=128,
            public_sku=False, path_b_suite_id=THIN_SUITE_ID, hourly_rate_cents=0,
        )
    catalog = store.catalog_for(tenant_id)
    if HALO_VULKAN_CATALOG not in catalog:
        catalog[HALO_VULKAN_CATALOG] = CatalogEntry(
            id=HALO_VULKAN_CATALOG, tenant_id=tenant_id, class_id=HALO_VULKAN_CLASS_ID,
            artifact_name="Qwen3-Coder-30B-A3B-Instruct-Q4_K_M.gguf",
            file_hash=HALO_VULKAN_SHA256, image_ref=image, quant="Q4_K_M",
            format="gguf", runtime=HALO_VULKAN_PROFILE, advertised_context=32768,
            onboarding_source_ref=HALO_VULKAN_SOURCE, size_bytes=18_556_689_568,
            per_1k_token_cents=0, loaded_hour_min_cents=0,
        )


def seed_marketplace(store) -> None:
    tenant_id = MARKETPLACE_TENANT_ID
    seed_halo_vulkan_fixture(store, tenant_id)
    now = datetime.now(UTC)
    classes = store.classes_for(tenant_id)
    if experimental_enrollment_enabled() and DARWIN_LAB_CLASS_ID not in classes:
        classes[DARWIN_LAB_CLASS_ID] = HardwareClass(
            id=DARWIN_LAB_CLASS_ID, tenant_id=tenant_id, vendor="Apple",
            sku="Experimental Apple silicon (enrollment only)",
            module="Apple silicon", memory_gb=0, public_sku=False,
            path_b_suite_id="", hourly_rate_cents=0,
            advertised_envelope="Test-plane enrollment only. No certification or marketplace capacity.",
            tokens_per_sec=None,
        )
    if HardwareClassId.NX_VOLUME not in classes:
        classes[HardwareClassId.NX_VOLUME] = HardwareClass(
            id=HardwareClassId.NX_VOLUME,
            tenant_id=tenant_id,
            vendor="Seeed",
            sku="Super J4012",
            module="Orin NX 16GB",
            memory_gb=16,
            public_sku=True,
            path_b_suite_id="",
            hourly_rate_cents=200,
            advertised_envelope="8B-class Q4 BYO. No tokens/sec until certified.",
            tokens_per_sec=None,
        )
    if HardwareClassId.AGX_LARGE not in classes:
        classes[HardwareClassId.AGX_LARGE] = HardwareClass(
            id=HardwareClassId.AGX_LARGE,
            tenant_id=tenant_id,
            vendor="NVIDIA",
            sku="AGX Orin 64GB",
            module="AGX Orin 64GB",
            memory_gb=64,
            public_sku=True,
            path_b_suite_id=THIN_SUITE_ID,
            hourly_rate_cents=800,
            advertised_envelope="32B Q4 job, 70B Q4 stretch. No tokens/sec until certified.",
            tokens_per_sec=None,
        )
    if HardwareClassId.THOR not in classes:
        classes[HardwareClassId.THOR] = HardwareClass(
            id=HardwareClassId.THOR,
            tenant_id=tenant_id,
            vendor="Seeed",
            sku="AGX Thor Dev Kit Bundle",
            module="T5000 128GB",
            memory_gb=128,
            public_sku=False,
            path_b_suite_id="",
            hourly_rate_cents=0,
            advertised_envelope="Lab class. Not a public SKU.",
            tokens_per_sec=None,
        )

    from hypermesh_service.benchmark_matrix import AGX_DRAFTS
    for key in HardwareClassId:
        if key not in classes:
            memory = 32 if key.endswith("-32gb") else 16 if key.endswith("-16gb") else 0
            classes[key] = HardwareClass(id=key, tenant_id=tenant_id, vendor=key.split("-")[0],
                sku=key, module=key, memory_gb=memory, public_sku=False,
                path_b_suite_id="pack-v1", hourly_rate_cents=0)
    thor = classes[HardwareClassId.THOR]
    if not thor.path_b_suite_id:
        classes[thor.id] = thor.model_copy(update={"path_b_suite_id": "pack-v1"})
    agx = classes.get(HardwareClassId.AGX_LARGE)
    if agx is not None and agx.path_b_suite_id in {"", "stub-suite-v1"}:
        classes[HardwareClassId.AGX_LARGE] = agx.model_copy(
            update={"path_b_suite_id": THIN_SUITE_ID}
        )

    catalog = store.catalog_for(tenant_id)
    for key, quant, digest, size in AGX_DRAFTS:
        if key not in catalog:
            catalog[key] = CatalogEntry(id=key, tenant_id=tenant_id, artifact_name=key,
                class_id=HardwareClassId.AGX_LARGE, quant=quant, format="gguf",
                file_hash=digest, size_bytes=size, per_1k_token_cents=0, loaded_hour_min_cents=0)
    if CATALOG_LLAMA_8B not in catalog:
        catalog[CATALOG_LLAMA_8B] = CatalogEntry(
            id=CATALOG_LLAMA_8B,
            tenant_id=tenant_id,
            artifact_name="Llama 3.1 8B Instruct Q4_K_M",
            class_id=HardwareClassId.AGX_LARGE,
            file_hash=None,
            image_ref=SEEDED_LLAMA_RUNTIME,
            size_bytes=LLAMA_8B_SIZE_BYTES,
            quant="Q4_K_M",
            format="gguf",
            runtime=None,
            advertised_context=None,
            certified=False,
            tokens_per_sec=None,
            per_1k_token_cents=15,
            loaded_hour_min_cents=400,
            origin=CatalogOrigin.SEED,
        )
    else:
        _backfill_llama_8b_size_bytes(catalog)
    _backfill_llama_8b_qualification(catalog)
    # Catalog rows are class-scoped and tenant/catalog IDs are unique. Never
    # relabel the AGX row to make a fresh NX host pass its manifest check.
    if CATALOG_LLAMA_8B_NX not in catalog:
        catalog[CATALOG_LLAMA_8B_NX] = CatalogEntry(
            id=CATALOG_LLAMA_8B_NX, tenant_id=tenant_id,
            artifact_name="Llama 3.1 8B Instruct Q4_K_M (Orin NX)",
            class_id=HardwareClassId.NX_VOLUME,
            file_hash=None, image_ref=None, size_bytes=None,
            quant=None, format=None, runtime=None, advertised_context=None,
            certified=False, tokens_per_sec=None,
            per_1k_token_cents=15, loaded_hour_min_cents=400,
            origin=CatalogOrigin.SEED,
        )
    _backfill_llama_8b_qualification(catalog, CATALOG_LLAMA_8B_NX, HardwareClassId.NX_VOLUME)
    for (
        catalog_id,
        artifact_name,
        class_id,
        quant,
        fmt,
        per_1k,
        loaded_hour,
    ) in CATALOG_PACK:
        if catalog_id in catalog:
            row = catalog[catalog_id]
            if (not row.benchmark_revision and row.origin == CatalogOrigin.SEED and row.class_id == class_id
                    and not all((row.file_hash, row.onboarding_source_ref, row.size_bytes,
                                 row.runtime, runtime_image_ok(row.image_ref)))
                    and (row.certified or row.tokens_per_sec is not None)):
                catalog[catalog_id] = row.model_copy(update={"certified": False, "tokens_per_sec": None})
            continue
        catalog[catalog_id] = CatalogEntry(
            id=catalog_id,
            tenant_id=tenant_id,
            artifact_name=artifact_name,
            class_id=class_id,
            file_hash=None,
            image_ref=None,
            quant=quant,
            format=fmt,
            runtime=None,
            advertised_context=None,
            certified=False,
            tokens_per_sec=None,
            per_1k_token_cents=per_1k,
            loaded_hour_min_cents=loaded_hour,
            origin=CatalogOrigin.SEED,
        )

    gateways = store.gateways_for(tenant_id)
    if os.environ.get("HYPERMESH_DEPLOYMENT_TIER") != "production":
        if FYBER_TEST_GATEWAY_ID not in gateways:
            raw = _seed_gateway_secret()
            gateways[FYBER_TEST_GATEWAY_ID] = GatewayRecord(
                id=FYBER_TEST_GATEWAY_ID,
                tenant_id=tenant_id,
                name=FYBER_GATEWAY_NAME,
                secret_hash=hash_gateway_secret(raw),
                credential_prefix=gateway_secret_prefix(raw),
                role=PlaneRole.GATEWAY,
                created_at=now,
            )
        elif os.environ.get("HYPERMESH_GATEWAY_SERVICE_SECRET"):
            raw = os.environ["HYPERMESH_GATEWAY_SERVICE_SECRET"]
            existing = gateways[FYBER_TEST_GATEWAY_ID]
            gateways[FYBER_TEST_GATEWAY_ID] = existing.model_copy(
                update={
                    "secret_hash": hash_gateway_secret(raw),
                    "credential_prefix": gateway_secret_prefix(raw),
                }
            )

    from hypermesh_service.fleet_health import ensure_fleet_health_config

    ensure_fleet_health_config(store, tenant_id)
