"""Test-plane enrollment identities, separate from marketplace qualification."""

import os
from types import SimpleNamespace

from fastapi import HTTPException

DARWIN_LAB_CLASS_ID = "darwin-arm64-lab"
HALO_VULKAN_CLASS_ID = "amd-halo-vulkan-lab"
HALO_VULKAN_PROFILE = "llama-cpp-vulkan"
HALO_VULKAN_CATALOG = "qwen3-coder-30b-a3b-halo-q4-k-m"


def experimental_enrollment_enabled() -> bool:
    # Runtime hardening and deployment tier are independent: pan-test runs
    # FASTAPI_ENV=production so signing/auth defaults remain production-safe.
    # An explicitly configured tier takes precedence, including empty/unknown
    # values, so a retained class cannot open admission outside the test tier.
    tier = os.environ.get("HYPERMESH_DEPLOYMENT_TIER")
    if tier is None:
        tier = os.environ.get("FASTAPI_ENV", "")
    return tier.strip().lower() == "test"


def halo_vulkan_test_enabled() -> bool:
    return (
        os.environ.get("HYPERMESH_DEPLOYMENT_TIER") == "test"
        and os.environ.get("HYPERMESH_HALO_VULKAN_TEST_FIXTURE") == "1"
    )


def require_experimental_admission(class_id: str) -> None:
    if class_id == DARWIN_LAB_CLASS_ID and not experimental_enrollment_enabled():
        raise HTTPException(409, "Experimental Darwin enrollment is test-plane only")
    if class_id == HALO_VULKAN_CLASS_ID and not halo_vulkan_test_enabled():
        raise HTTPException(409, "Halo Vulkan enrollment fixture is disabled")


def require_qualified_class(class_id: str) -> None:
    if class_id == DARWIN_LAB_CLASS_ID:
        raise HTTPException(409, "Experimental Darwin class is enrollment-only; certification and selling are unavailable")

def require_halo_vulkan_scope(class_id: str | None, *, self_use: bool) -> None:
    if (class_id != HALO_VULKAN_CLASS_ID or not halo_vulkan_test_enabled()
            or not self_use):
        raise HTTPException(409, "Halo Vulkan requires a device-bound TEST self-use lease")


def require_halo_capacity(store, tenant_id, device_id) -> None:
    authority = getattr(store, "shared_capacity", None)
    participant = SimpleNamespace(tenant_id=tenant_id, device_id=device_id)
    if authority is None or not authority.covers(participant):
        raise HTTPException(503, "Halo TEST host has no shared physical capacity binding")
