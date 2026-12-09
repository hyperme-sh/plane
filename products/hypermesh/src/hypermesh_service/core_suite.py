"""Core cert suite for enrolled compact-cert jobs.

Local fallback mirroring AIuditor ``POST /suite/seed`` (pack-v1 /
class-scoped 8B entries for agx-large and nx-volume). Prefer
``program_client.pick_core_suite`` when ``AIUDITOR_SERVICE_URL`` is set.
Compact-cert does not walk the full catalog (no Qwen32B / Llama70B re-soak).
"""

from __future__ import annotations

from hypermesh_service.catalog_pack import CATALOG_LLAMA_8B, CATALOG_LLAMA_8B_NX, PACK_ID
from hypermesh_service.domain.models import HardwareClassId
from hypermesh_service.experimental_classes import HALO_VULKAN_CATALOG, HALO_VULKAN_CLASS_ID

CORE_SUITE_ID = PACK_ID

# class_id -> catalog ids. Keep in sync with aiuditor_service.program.CORE_SUITE_SEED.
CORE_SUITE_BY_CLASS: dict[str, tuple[str, ...]] = {
    HardwareClassId.AGX_LARGE: (CATALOG_LLAMA_8B,),
    HardwareClassId.NX_VOLUME: (CATALOG_LLAMA_8B_NX,),
    HALO_VULKAN_CLASS_ID: (HALO_VULKAN_CATALOG,),
}


def resolve_core_suite(class_id: str | None) -> tuple[str, str]:
    """Return (suite_id, primary catalog_id) from local constants."""

    key = (class_id or "").strip()
    catalogs = CORE_SUITE_BY_CLASS.get(key, (CATALOG_LLAMA_8B,))
    return CORE_SUITE_ID, catalogs[0]


def core_catalog_ids(class_id: str | None) -> tuple[str, ...]:
    key = (class_id or "").strip()
    return CORE_SUITE_BY_CLASS.get(key, (CATALOG_LLAMA_8B,))
