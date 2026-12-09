"""Channel dispatch and retries against the nightly-owned PostgreSQL fixture."""
import copy
import json
import os
import uuid
import pytest
from test_private_validation_postgres import lab, async_engine, plane, planned, validation
from hypermesh_service.domain.models import AgentJob

pytestmark = pytest.mark.integration

@pytest.mark.parametrize("field", ["image_ref", "runtime_image"])
async def test_channel_dispatch_retry_and_scope(lab, monkeypatch, field):
    profile = json.loads(os.environ["HYPERMESH_MODEL_RUNTIME_PROFILES"])[0]
    profile.pop("image_ref")
    image = "ghcr.io/fyberlabs/test:test"
    profile[field] = image
    monkeypatch.setenv("HYPERMESH_RUNTIME_IMAGE_REPOSITORIES", '["ghcr.io/fyberlabs/test"]')
    monkeypatch.setenv("HYPERMESH_MODEL_RUNTIME_PROFILES", json.dumps([profile]))
    device = lab[5]
    row, _, _ = await planned(lab)
    first = await validation.next_lab_job(device)
    second = await validation.next_lab_job(device)
    assert first and second
    assert first.job_id == second.job_id == uuid.UUID(row["lab_job_id"])
    assert first.image_ref == second.image_ref == image
    assert first.file_hash == second.file_hash == "sha256:" + "a" * 64
    payload = first.model_dump()
    assert "image_digest" not in payload
    payload["peer_patch_metadata"] = "additive"
    assert AgentJob.model_validate(payload).image_ref == image
    foreign = copy.copy(device)
    foreign.tenant_id = uuid.uuid4()
    assert await validation.next_lab_job(foreign) is None
    foreign = copy.copy(device)
    foreign.id = uuid.uuid4()
    assert await validation.next_lab_job(foreign) is None
