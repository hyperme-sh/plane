"""Self-healing certification convergence: renew, retry, reap, categories."""
from datetime import UTC, datetime, timedelta
import uuid

import pytest

from host_fixture import FYBER_AGX_DEVICE_ID
from hypermesh_service.certification_convergence import (
    CERT_JOB_PENDING_MAX_AGE,
    CertificationBlockCategory,
    certification_block_category,
    certification_progress,
    prepare_device_cert_convergence,
    reap_stuck_cert_jobs,
    renewal_job_identity,
    retry_backoff_ready,
    retry_generation_for_device,
)
from hypermesh_service.domain.models import (
    CertJob,
    JobKind,
    JobStatus,
    PathBState,
    SellState,
)
from hypermesh_service.leases import apply_job_result
from hypermesh_service.recertification import observe_environment, renew_if_due
from hypermesh_service.scorecard import record_scorecard
from hypermesh_service.seed import SEEDED_LLAMA_RUNTIME
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.seed import CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID
from hypermesh_service.store import HypermeshStore, new_seeded_store

ENV_A = "sha256:" + "a" * 64
ENV_B = "sha256:" + "b" * 64


def _fixture(*, age=timedelta(0), lab=False):
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    now = datetime.now(UTC)
    device = device.model_copy(
        update={
            "enrolled": True,
            "lab": lab,
            "sell_state": SellState.PAUSED,
            "path_b_state": PathBState.UNCERTIFIED,
            "last_path_b_at": None,
            "observed_environment_hash": ENV_A,
            "certified_environment_hash": None,
        }
    )
    store.devices_for(device.tenant_id)[device.id] = device
    return store, device, now


def _progress(store, device, now):
    category = certification_block_category(store, device, now=now)
    return certification_progress(store, device, category, now=now)


def _pending_compact(store, device):
    return [
        j
        for j in store.jobs_for(device.tenant_id).values()
        if j.device_id == device.id
        and j.kind is JobKind.COMPACT_CERT
        and j.status is JobStatus.PENDING
    ]


@pytest.mark.asyncio
async def test_fresh_enroll_heartbeat_queues_job_then_green(program_client):
    store, device, now = _fixture()
    await renew_if_due(store, device, now=now, program=program_client)
    jobs = _pending_compact(store, device)
    assert len(jobs) == 1
    assert _progress(store, device, now).state == "pending"
    program_client.envelopes[(device.class_id, CATALOG_LLAMA_8B)] = {"decode_tok_s": 10.0}
    record_scorecard(
        store, device.tenant_id, device, catalog_id=jobs[0].catalog_id,
        environment_hash=ENV_A, certification_job_id=jobs[0].id, image_hash=ENV_A,
        runtime="nvidia", prompt_pack=jobs[0].suite_id, sample_ms=1000, decode_tok_s=10,
        sustained=False, thermal_c=40, image_ref=SEEDED_LLAMA_RUNTIME,
    )
    result = await apply_job_result(
        store, device.tenant_id, jobs[0], passed=True, image_hash=ENV_A, environment_hash=ENV_A,
        program=program_client,
    )
    assert result.status is JobStatus.PASSED
    current = store.devices_for(device.tenant_id)[device.id]
    assert current.path_b_state is PathBState.GREEN
    assert current.sell_state is SellState.PAUSED
    reported = current.last_path_b_at or now
    progress = current.to_host_status(store=store).certification_progress
    assert progress.state == "certified"
    assert progress.last_verdict == "passed"
    reset = current.model_copy(update={"path_b_state": PathBState.UNCERTIFIED,
                                       "certified_environment_hash": None})
    reset_progress = _progress(store, reset, reported)
    assert reset_progress.last_verdict == "passed"
    assert reset_progress.last_verdict_at == reported
    assert certification_block_category(store, current, now=reported) is CertificationBlockCategory.CERTIFIED
    replacement = result.model_copy(update={
        "id": uuid.uuid4(), "status": JobStatus.PENDING, "created_at": reported,
        "completed_at": None, "result_effects_completed_at": None,
    })
    store.jobs_for(device.tenant_id)[replacement.id] = replacement
    progress = _progress(store, current, reported)
    assert progress.state == "pending"
    assert progress.last_verdict == "passed"
    assert current.to_host_status(store=store).certification_fresh is True


@pytest.mark.asyncio
async def test_environment_change_recerts(program_client):
    store, device, now = _fixture()
    device = device.model_copy(
        update={
            "path_b_state": PathBState.GREEN,
            "last_path_b_at": now,
            "certified_environment_hash": ENV_A,
            "sell_state": SellState.SELLING,
        }
    )
    store.devices_for(device.tenant_id)[device.id] = device
    changed = observe_environment(device, ENV_B, now=now + timedelta(seconds=1))
    store.devices_for(device.tenant_id)[device.id] = changed
    assert certification_block_category(store, changed, now=now) is CertificationBlockCategory.INVENTORY_DRIFT
    await renew_if_due(store, changed, now=now, program=program_client)
    pending = _pending_compact(store, device)
    assert len(pending) == 1 and pending[0].environment_hash == ENV_B
    progress = _progress(store, changed, now + timedelta(seconds=1))
    assert progress.state == "waiting"
    assert progress.reason == "inventory_drift"
    # The new assignment is observable once it belongs to the current environment epoch.
    pending_job = pending[0].model_copy(update={"created_at": now + timedelta(seconds=1)})
    store.jobs_for(device.tenant_id)[pending_job.id] = pending_job
    assert _progress(store, changed, now + timedelta(seconds=1)).state == "pending"


@pytest.mark.asyncio
async def test_failed_job_retries_after_bounded_backoff(program_client):
    store, device, now = _fixture()
    await renew_if_due(store, device, now=now, program=program_client)
    job = _pending_compact(store, device)[0]
    await apply_job_result(store, device.tenant_id, job, passed=False, image_hash=None, environment_hash=ENV_A)
    assert not retry_backoff_ready(
        store.devices_for(device.tenant_id)[device.id],
        store.jobs_for(device.tenant_id),
        now=now + timedelta(minutes=1),
    )
    current = store.devices_for(device.tenant_id)[device.id]
    progress = _progress(store, current, now + timedelta(minutes=1))
    assert progress.state == "retry_scheduled"
    assert progress.retry_at == store.jobs_for(device.tenant_id)[job.id].completed_at + timedelta(minutes=5)
    assert progress.last_verdict == "failed"
    held = current.model_copy(update={"owner_close_requested_at": datetime.now(UTC)})
    held_progress = _progress(store, held, now + timedelta(minutes=1))
    assert held_progress.state == "blocked"
    assert held_progress.reason == "owner_closure_draining"
    assert held_progress.retry_at is None
    later = now + timedelta(minutes=6)
    assert retry_backoff_ready(store.devices_for(device.tenant_id)[device.id], store.jobs_for(device.tenant_id), now=later)
    await renew_if_due(store, store.devices_for(device.tenant_id)[device.id], now=later, program=program_client)
    jobs = _pending_compact(store, device)
    assert len(jobs) == 1 and jobs[0].id != job.id


def test_native_certification_reports_owner_drain():
    from hypermesh_service.experimental_classes import DARWIN_LAB_CLASS_ID

    store, device, now = _fixture()
    held = device.model_copy(update={"class_id": DARWIN_LAB_CLASS_ID, "owner_close_requested_at": datetime.now(UTC)})
    progress = _progress(store, held, now)
    assert progress.state == "blocked"
    assert progress.reason == "owner_closure_draining"


@pytest.mark.asyncio
async def test_stuck_pending_job_reaped_and_retried(program_client):
    store, device, now = _fixture()
    stale_id = uuid.uuid4()
    store.jobs_for(device.tenant_id)[stale_id] = CertJob(
        id=stale_id,
        tenant_id=device.tenant_id,
        device_id=device.id,
        kind=JobKind.COMPACT_CERT,
        suite_id="pack-v1",
        catalog_id=CATALOG_LLAMA_8B,
        environment_hash=ENV_A,
        created_at=now - CERT_JOB_PENDING_MAX_AGE - timedelta(minutes=1),
    )
    assert _progress(store, device, now).state == "waiting"
    assert reap_stuck_cert_jobs(store, device, now=now) == 1
    reaped = store.jobs_for(device.tenant_id)[stale_id]
    assert reaped.status is JobStatus.FAILED
    await renew_if_due(store, device, now=now, program=program_client)
    pending = _pending_compact(store, device)
    assert len(pending) == 1 and pending[0].id != stale_id


@pytest.mark.asyncio
async def test_restart_mid_job_leaves_pending_until_reaped_or_completed(program_client):
    store, device, now = _fixture()
    await renew_if_due(store, device, now=now, program=program_client)
    job = _pending_compact(store, device)[0]
    restored = HypermeshStore(store._persist)
    other = restored.devices_for(device.tenant_id)[device.id]
    assert _pending_compact(restored, other)[0].id == job.id
    generation = retry_generation_for_device(other, restored.jobs_for(device.tenant_id), now=now)
    assert renewal_job_identity(other, kind=JobKind.COMPACT_CERT, now=now, retry_generation=generation) == job.id
