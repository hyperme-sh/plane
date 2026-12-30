"""Catalog pack certification measures. Not a public site page.

Rows stay off the public catalog until a host certification bench tags them
with an approved runtime tag and a timed sample.
"""

from __future__ import annotations

import re

from hypermesh_service.domain.models import HardwareClassId

PACK_ID = "pack-v1"
CATALOG_LLAMA_8B = "llama-3.1-8b-q4"
CATALOG_LLAMA_8B_NX = "llama-3.1-8b-q4-nx"

# name, artifact, class, quant, format, per_1k_token_cents, loaded_hour_min_cents
CATALOG_PACK: tuple[tuple[str, str, str, str | None, str | None, int, int], ...] = (
    (
        "whisper-small",
        "Whisper small",
        HardwareClassId.NX_VOLUME,
        "int8",
        "whisper",
        5,
        100,
    ),
    (
        "embed-minilm",
        "all-MiniLM-L6-v2",
        HardwareClassId.NX_VOLUME,
        None,
        "embed",
        2,
        50,
    ),
    (
        "qwen-2.5-32b-q4",
        "Qwen 2.5 32B Q4",
        HardwareClassId.AGX_LARGE,
        "Q4",
        "gguf",
        40,
        800,
    ),
    (
        "llama-3.1-70b-q4",
        "Llama 3.1 70B Instruct Q4",
        HardwareClassId.AGX_LARGE,
        "Q4",
        "gguf",
        80,
        1200,
    ),
)

_OCI_REPO_DIGEST = re.compile(r"^[a-z0-9][a-z0-9._/-]*@sha256:[0-9a-f]{64}$")


def oci_repo_digest(value: str | None) -> str:
    """Return a registry/name@sha256:64hex pin. Empty string if it is not one.

    Bare ``sha256:hex`` and invented placeholders are not a pin.
    """

    digest = (value or "").strip().lower()
    if "/" not in digest or not _OCI_REPO_DIGEST.fullmatch(digest):
        return ""
    return digest


def runtime_reference(value: str | None) -> str:
    from hypermesh_service.runtime_images import runtime_image
    try:
        return runtime_image(value)
    except ValueError:
        return ""


def catalog_is_public(catalog_id: str, *, certified: bool, image_ref: str | None) -> bool:
    """All catalog rows require an approved runtime and a soak."""

    from hypermesh_service.experimental_classes import HALO_VULKAN_CATALOG

    if catalog_id == HALO_VULKAN_CATALOG:
        return False
    return bool(certified and runtime_reference(image_ref))


def benchable(row) -> bool:
    if row.runtime == "metal":
        return visible_catalog_row(row)
    return bool(row.runtime and row.onboarding_source_ref and (row.size_bytes or 0) > 0
                and re.fullmatch(r"sha256:[a-f0-9]{64}", row.file_hash or "")
                and runtime_reference(row.image_ref))



def visible_catalog_row(row):
    if not row.benchmark_revision:
        return catalog_is_public(row.id, certified=row.certified, image_ref=row.image_ref)
    from hypermesh_service.benchmark_matrix import checked_image
    from fastapi import HTTPException
    if not row.certified or not row.benchmark_envelope:
        return False
    try:
        terms = row.benchmark_envelope
        if row.runtime == "metal" and terms.get("metal_channel") is True:
            if not terms.get("runtime_sha256") or not terms.get("collector_commit"):
                return False
            terms = {"runner_version": terms.get("runner_version")}
        checked_image(row.runtime, row.image_ref, terms)
    except (HTTPException, ValueError):
        return False
    return True
