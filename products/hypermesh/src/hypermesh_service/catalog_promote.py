"""Promote an allowed upload into a class-scoped catalog row.

AIuditor admission allow calls this. The row stays uncertified until a green
lab scorecard stamps decode_tok_s + digest. Deny never reaches here.
"""

from __future__ import annotations

import uuid

from fastapi import HTTPException

from hypermesh_service.domain.models import (
    CatalogEntry,
    CatalogOrigin,
    CatalogPromote,
)
from hypermesh_service.lab_queue import normalize_catalog_id
from hypermesh_service.store import HypermeshStore

CLASS_ID_REQUIRED = "class_id is required"
CATALOG_ID_REQUIRED = "catalog_id is required"
FILE_HASH_REQUIRED = "file_hash is required"
ADMISSION_REQUIRED = "admission_id is required"
CLASS_MISMATCH = "catalog row class_id does not match promote"


def promote_upload_catalog(
    store: HypermeshStore,
    tenant_id: uuid.UUID,
    body: CatalogPromote,
) -> CatalogEntry:
    """Insert or refresh an origin=upload stub for the intended class only."""

    class_id = (body.class_id or "").strip()
    catalog_id = normalize_catalog_id(body.catalog_id)
    file_hash = (body.file_hash or "").strip()
    if not class_id:
        raise HTTPException(status_code=400, detail=CLASS_ID_REQUIRED)
    if not catalog_id:
        raise HTTPException(status_code=400, detail=CATALOG_ID_REQUIRED)
    if not file_hash:
        raise HTTPException(status_code=400, detail=FILE_HASH_REQUIRED)
    if body.admission_id is None:
        raise HTTPException(status_code=400, detail=ADMISSION_REQUIRED)

    existing = store.catalog_for(tenant_id).get(catalog_id)
    if existing is not None:
        if existing.class_id != class_id:
            raise HTTPException(status_code=409, detail=CLASS_MISMATCH)
        updates: dict[str, object] = {
            "origin": CatalogOrigin.UPLOAD,
            "admission_id": body.admission_id,
            "file_hash": file_hash[:256],
        }
        if body.quant and not existing.quant:
            updates["quant"] = body.quant[:32]
        if body.format and not existing.format:
            updates["format"] = body.format[:32]
        if body.runtime and not existing.runtime:
            updates["runtime"] = body.runtime[:64]
        # Never flip certified here — lab scorecard only.
        updated = existing.model_copy(update=updates)
        store.catalog_for(tenant_id)[catalog_id] = updated
        return updated

    row = CatalogEntry(
        id=catalog_id,
        tenant_id=tenant_id,
        artifact_name=(body.artifact_name or catalog_id)[:120],
        class_id=class_id,
        file_hash=file_hash[:256],
        quant=body.quant,
        format=body.format or "gguf",
        runtime=body.runtime,
        certified=False,
        tokens_per_sec=None,
        per_1k_token_cents=body.per_1k_token_cents,
        loaded_hour_min_cents=body.loaded_hour_min_cents,
        origin=CatalogOrigin.UPLOAD,
        admission_id=body.admission_id,
    )
    store.catalog_for(tenant_id)[catalog_id] = row
    return row
