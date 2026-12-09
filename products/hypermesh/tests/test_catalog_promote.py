"""Upload admission promote stamps an uncertified class-scoped catalog row."""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

from hypermesh_service.catalog_promote import CLASS_MISMATCH, promote_upload_catalog
from hypermesh_service.domain.models import CatalogOrigin, CatalogPromote
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store


def test_promote_upload_catalog_stays_uncertified_for_class():
    store = new_seeded_store()
    admission_id = uuid.uuid4()
    row = promote_upload_catalog(
        store,
        MARKETPLACE_TENANT_ID,
        CatalogPromote(
            catalog_id="upload-agx-large-aabb",
            class_id="agx-large",
            artifact_name="upload-agx-large-aabb",
            file_hash="sha256:" + ("aa" * 32),
            admission_id=admission_id,
            format="gguf",
        ),
    )
    assert row.origin is CatalogOrigin.UPLOAD
    assert row.certified is False
    assert row.admission_id == admission_id
    assert row.class_id == "agx-large"
    assert store.catalog_for(MARKETPLACE_TENANT_ID)[row.id].origin is CatalogOrigin.UPLOAD


def test_promote_rejects_class_mismatch_on_existing_row():
    store = new_seeded_store()
    admission_id = uuid.uuid4()
    promote_upload_catalog(
        store,
        MARKETPLACE_TENANT_ID,
        CatalogPromote(
            catalog_id="upload-clash",
            class_id="agx-large",
            artifact_name="upload-clash",
            file_hash="sha256:" + ("bb" * 32),
            admission_id=admission_id,
        ),
    )
    with pytest.raises(HTTPException) as exc:
        promote_upload_catalog(
            store,
            MARKETPLACE_TENANT_ID,
            CatalogPromote(
                catalog_id="upload-clash",
                class_id="nx-volume",
                artifact_name="upload-clash",
                file_hash="sha256:" + ("bb" * 32),
                admission_id=admission_id,
            ),
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == CLASS_MISMATCH
