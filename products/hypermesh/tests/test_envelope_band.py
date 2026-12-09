from __future__ import annotations
from host_fixture import FYBER_HOST_ORG_ID
"""Compact-cert class envelope band checks."""


import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.domain.models import (
    CertJob,
    Device,
    JobKind,
    JobStatus,
    LoadedInstanceState,
    PathAAttest,
    PathBState,
    PlaneRole,
    ScorecardRecord,
)
from hypermesh_service.envelope_band import (
    DECODE_OUTSIDE,
    NO_ENVELOPE,
    within_class_band,
)
from hypermesh_service.leases import apply_job_result
from hypermesh_service.program_client import LocalProgramClient
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import new_seeded_store


def test_within_class_band_fail_closed_and_tolerance():
    assert within_class_band(
        decode_tok_s=10.0, thermal_c=50.0, envelope=None
    ).reason == NO_ENVELOPE

    class Env:
        decode_tok_s = 10.0
        thermal_c = 50.0

    ok = within_class_band(decode_tok_s=11.0, thermal_c=55.0, envelope=Env())
    assert ok.ok is True
    bad = within_class_band(decode_tok_s=14.0, thermal_c=55.0, envelope=Env())
    assert bad.ok is False
    assert bad.reason == DECODE_OUTSIDE


@pytest.mark.asyncio
async def test_outside_band_rejects_benchmark_and_keeps_prior_certification():
    store = new_seeded_store()
    program = LocalProgramClient()
    await program.record_envelope(
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        file_hash="sha256:" + ("ab" * 32),
        runtime="nvidia",
        decode_tok_s=10.0,
        thermal_c=50.0,
    )
    device = Device(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        host_org_id=FYBER_HOST_ORG_ID,
        serial="RENTER-BAND-01",
        path_a=PathAAttest(
            sku="AGX Orin 64GB",
            vendor="NVIDIA",
            module="AGX Orin 64GB",
            intake_result="accepted",
            identity="renter-band-01",
        ),
        path_b_state=PathBState.UNCERTIFIED,
        loaded_instance_state=LoadedInstanceState.NONE,
        enrolled=True,
        lab=False,
        role=PlaneRole.HOST,
        created_at=datetime.now(UTC),
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        suite_id="pack-v1",
        kind=JobKind.COMPACT_CERT,
        catalog_id=CATALOG_LLAMA_8B,
        status=JobStatus.PENDING,
        created_at=datetime.now(UTC),
    )
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id] = job
    card = ScorecardRecord(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        catalog_id=CATALOG_LLAMA_8B,
        class_id="agx-large",
        serial=device.serial or "",
        image_hash="sha256:host",
        runtime="nvidia",
        prompt_pack="pack-v1",
        sample_ms=800,
        decode_tok_s=10.5,
        sustained=False,
        thermal_c=52.0,
        recorded_at=datetime.now(UTC),
    )
    store.scorecards_for(MARKETPLACE_TENANT_ID)[card.id] = card

    updated = await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job,
        passed=True,
        image_hash="sha256:host",
        program=program,
    )
    assert updated.status is JobStatus.PASSED
    device = store.devices_for(MARKETPLACE_TENANT_ID)[device.id]
    assert device.path_b_state is PathBState.GREEN

    # An out-of-band benchmark fails without overwriting the accepted certificate.
    job2 = job.model_copy(
        update={"id": uuid.uuid4(), "status": JobStatus.PENDING, "completed_at": None}
    )
    store.jobs_for(MARKETPLACE_TENANT_ID)[job2.id] = job2
    store.scorecards_for(MARKETPLACE_TENANT_ID)[card.id] = card.model_copy(
        update={"decode_tok_s": 20.0}
    )
    failed = await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job2,
        passed=True,
        image_hash="sha256:host",
        program=program,
    )
    assert failed.status is JobStatus.FAILED
    assert failed.dispatch_skip_reason == "Certification rejected: decode_tok_s outside class band"
    assert store.devices_for(MARKETPLACE_TENANT_ID)[device.id] == device


@pytest.mark.asyncio
async def test_compact_cert_fail_closed_without_envelope():
    store = new_seeded_store()
    program = LocalProgramClient()
    device = Device(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id="agx-large",
        host_org_id=FYBER_HOST_ORG_ID,
        serial="RENTER-BAND-02",
        path_a=PathAAttest(
            sku="AGX Orin 64GB",
            vendor="NVIDIA",
            module="AGX Orin 64GB",
            intake_result="accepted",
            identity="renter-band-02",
        ),
        path_b_state=PathBState.UNCERTIFIED,
        loaded_instance_state=LoadedInstanceState.NONE,
        enrolled=True,
        lab=False,
        role=PlaneRole.HOST,
        created_at=datetime.now(UTC),
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=device.id,
        suite_id="pack-v1",
        kind=JobKind.COMPACT_CERT,
        catalog_id=CATALOG_LLAMA_8B,
        status=JobStatus.PENDING,
        created_at=datetime.now(UTC),
    )
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id] = job
    failed = await apply_job_result(
        store,
        MARKETPLACE_TENANT_ID,
        job,
        passed=True,
        image_hash="sha256:host",
        program=program,
    )
    assert failed.status is JobStatus.FAILED
    assert failed.dispatch_skip_reason == "Certification rejected: no timed sample"
    assert store.devices_for(MARKETPLACE_TENANT_ID)[device.id] == device


@pytest.mark.parametrize("rate,accepted", [(9.0,True),(11.0,True),(8.999,False),(11.001,False)])
def test_initial_ten_percent_boundaries(rate,accepted):
    from types import SimpleNamespace
    envelope=SimpleNamespace(decode_tok_s=10.0, thermal_c=None)
    assert within_class_band(decode_tok_s=rate,thermal_c=None,envelope=envelope).ok is accepted


@pytest.mark.parametrize("sample,accepted", [
    (9.27, True), (11.33, True),
    (9.269999999, False), (11.330000001, False),
    (float("nan"), False), (float("inf"), False),
])
def test_decimal_band_boundaries(sample, accepted):
    class Env:
        decode_tok_s = 10.3
        thermal_c = None

    assert within_class_band(
        decode_tok_s=sample, thermal_c=None, envelope=Env()
    ).ok is accepted
