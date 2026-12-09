"""Certification and model measurements follow the current software inventory."""
from datetime import UTC, datetime, timedelta
import uuid

import pytest
from fastapi import HTTPException

from host_fixture import FYBER_AGX_DEVICE_ID
from conftest import agent_headers, enroll_seed_secret
from hypermesh_service.domain.models import JobKind, JobStatus, PathBState
from hypermesh_service.host_certification import device_available_to_schedule
from hypermesh_service.leases import apply_job_result
from hypermesh_service.recertification import (
    CERT_MAX_AGE, certification_current, certification_slot, observe_environment, renew_if_due, scorecard_fresh,
)
from hypermesh_service.scorecard import record_scorecard
from hypermesh_service.seed import MARKETPLACE_TENANT_ID, CATALOG_LLAMA_8B, SEEDED_LLAMA_RUNTIME
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.store import HypermeshStore, new_seeded_store

A = "sha256:" + "a" * 64
B = "sha256:" + "b" * 64


def fixture(app=None, age=timedelta(0)):
    store = getattr(app.state, "hm_store", None) if app is not None else None
    store = store or new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    now = datetime.now(UTC)
    device = device.model_copy(update={
        "enrolled": True, "lab": False, "path_b_state": PathBState.GREEN,
        "last_path_b_at": now-age, "observed_environment_hash": A,
        "certified_environment_hash": None if age == CERT_MAX_AGE else A,
    })
    store.devices_for(device.tenant_id)[device.id] = device
    return store, device, now


def pending(store, device):
    return [j for j in store.jobs_for(device.tenant_id).values()
            if j.device_id == device.id and j.kind is JobKind.COMPACT_CERT and j.status is JobStatus.PENDING]


def test_age_does_not_invalidate_a_certificate_bound_to_current_inventory():
    _, device, now = fixture()
    assert certification_current(device, now=now)
    assert certification_current(device, now=now+30*CERT_MAX_AGE)
    changed = observe_environment(device, B)
    assert not device_available_to_schedule(changed)
    assert observe_environment(changed, None).observed_environment_hash == ""
    assert not certification_current(observe_environment(changed, None), now=now)
    assert not certification_current(observe_environment(changed, A), now=now)


@pytest.mark.asyncio
async def test_due_renewal_is_durable_and_idempotent(app):
    store, device, now = fixture(app, CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    job = pending(store, device)[0]
    assert job.environment_hash == A
    restored = HypermeshStore(store._persist)
    await renew_if_due(restored, restored.devices_for(device.tenant_id)[device.id], now=now)
    assert [j.id for j in pending(restored, device)] == [job.id]


@pytest.mark.asyncio
async def test_drift_replaces_old_pending_job_and_old_result_cannot_green(app):
    store, device, now = fixture(app, CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    old = pending(store, device)[0]
    changed = observe_environment(device, B)
    store.devices_for(device.tenant_id)[device.id] = changed
    await renew_if_due(store, changed, now=now)
    new = pending(store, device)[0]
    assert new.id != old.id and new.environment_hash == B
    result = await apply_job_result(store, device.tenant_id, old, passed=True, image_hash=A, environment_hash=A)
    assert result.status is JobStatus.FAILED
    current = store.devices_for(device.tenant_id)[device.id]
    assert current.certified_environment_hash is None
    assert not certification_current(current)


@pytest.mark.asyncio
async def test_busy_host_defers_renewal_without_reopening_placement(app, monkeypatch):
    store, device, now = fixture(app, CERT_MAX_AGE)
    monkeypatch.setattr("hypermesh_service.recertification.occupied_for_certification", lambda *a: True)
    await renew_if_due(store, device, now=now)
    assert not pending(store, device)
    assert not device_available_to_schedule(device)
    monkeypatch.setattr("hypermesh_service.recertification.occupied_for_certification", lambda *a: False)
    await renew_if_due(store, device, now=now)
    assert len(pending(store, device)) == 1


def test_cross_replica_mutation_lock_releases_on_error(app):
    store, device, _ = fixture(app)
    other = HypermeshStore(store._persist)
    with pytest.raises(RuntimeError):
        with certification_slot(store, device):
            with pytest.raises(HTTPException) as exc:
                with certification_slot(other, device):
                    pass
            assert exc.value.status_code == 429
            raise RuntimeError("cancelled")
    with certification_slot(other, device):
        pass


@pytest.mark.asyncio
@pytest.mark.parametrize("class_id", ["agx-large", "nx-volume"])
async def test_new_sample_renews_and_replayed_result_does_not_extend_expiry(app, program_client, class_id):
    store, device, now = fixture(app, CERT_MAX_AGE)
    device = device.model_copy(update={"class_id": class_id, "path_b_state": PathBState.SUSPENDED})
    store.devices_for(device.tenant_id)[device.id] = device
    await renew_if_due(store, device, now=now, program=program_client)
    job = pending(store, device)[0]
    program_client.envelopes[(device.class_id, job.catalog_id)] = {"decode_tok_s": 10.0}
    row = record_scorecard(store, device.tenant_id, device, catalog_id=job.catalog_id,
        environment_hash=A, certification_job_id=job.id, image_hash=A, runtime="nvidia",
        prompt_pack=job.suite_id, sample_ms=1000, decode_tok_s=10, sustained=False,
        thermal_c=40, image_ref=SEEDED_LLAMA_RUNTIME)
    result = await apply_job_result(store, device.tenant_id, job, passed=True, image_hash=A,
                                    environment_hash=A, program=program_client)
    assert result.status is JobStatus.PASSED
    current = store.devices_for(device.tenant_id)[device.id]
    assert certification_current(current)
    status = current.to_host_status(store=store)
    assert status.path_b_state is PathBState.GREEN
    assert status.certification_fresh is True
    assert status.certification_block_category == "certified"
    assert row.environment_hash == current.certified_environment_hash
    assert row.certification_job_id == job.id
    assert scorecard_fresh(current, row)
    assert scorecard_fresh(observe_environment(current, B), row) is False
    accepted = current.last_path_b_at
    await apply_job_result(store, device.tenant_id, job, passed=True, image_hash=A,
                           environment_hash=A, program=program_client)
    assert store.devices_for(device.tenant_id)[device.id].last_path_b_at == accepted


@pytest.mark.asyncio
async def test_scorecard_rejects_wrong_environment_or_job(app):
    store, device, now = fixture(app, CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    job = pending(store, device)[0]
    for env, job_id in [(B, job.id), (A, uuid.uuid4())]:
        with pytest.raises(HTTPException) as exc:
            record_scorecard(store, device.tenant_id, device, catalog_id=job.catalog_id,
                environment_hash=env, certification_job_id=job_id, image_hash=A, runtime="nvidia",
                prompt_pack=job.suite_id, sample_ms=1000, decode_tok_s=10, sustained=False, thermal_c=40)
        assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_real_heartbeat_adopts_inventory_and_queues_one_renewal(http_client, app, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    for _ in range(2):
        res = await http_client.post('/api/v1/hypermesh/agent/heartbeat', headers=headers,
            json={"device_id": str(FYBER_AGX_DEVICE_ID), "environment_hash": A, "uptime_s": 100})
        assert res.status_code == 200, res.text
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert device.observed_environment_hash == A
    bootstrap = [j for j in store.jobs_for(device.tenant_id).values()
                 if j.device_id == device.id and j.kind is JobKind.PATH_B and j.status is JobStatus.PENDING]
    assert len(bootstrap) == 1 and bootstrap[0].catalog_id == CATALOG_LLAMA_8B
    assert not pending(store, device)
    status = device.to_host_status()
    assert status.certification_fresh is False
    assert not device_available_to_schedule(device)


def test_strict_rollout_blocks_legacy_agents(app, monkeypatch):
    _, device, _ = fixture(app)
    legacy = device.model_copy(update={"observed_environment_hash": None})
    monkeypatch.setenv("HYPERMESH_REQUIRE_ENVIRONMENT_CERTIFICATION", "1")
    assert not device_available_to_schedule(legacy)


@pytest.mark.asyncio
async def test_reverted_inventory_gets_a_new_job_epoch(app):
    store, device, now = fixture(app, CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    first = pending(store, device)[0]
    changed = observe_environment(device, B, now=now)
    store.devices_for(device.tenant_id)[device.id] = changed
    await renew_if_due(store, changed, now=now)
    reverted = observe_environment(changed, A, now=now+timedelta(seconds=1))
    store.devices_for(device.tenant_id)[device.id] = reverted
    await renew_if_due(store, reverted, now=now+timedelta(seconds=1))
    assert pending(store, device)[0].id != first.id
    assert not certification_current(reverted)


@pytest.mark.asyncio
async def test_unbound_result_cannot_green_or_delay_the_next_measurement(app):
    store, device, now = fixture(app, CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    job = pending(store, device)[0]
    result = await apply_job_result(store, device.tenant_id, job, passed=True, image_hash=A)
    assert result.status is JobStatus.FAILED
    assert result.dispatch_skip_reason == "Certification result outside assigned environment"
    current = store.devices_for(device.tenant_id)[device.id]
    assert not certification_current(current)
    assert result.completed_at is not None
    await renew_if_due(store, current, now=result.completed_at)
    retry, = pending(store, device)
    assert retry.id != job.id
    assert retry.environment_hash == A


@pytest.mark.asyncio
async def test_bound_failed_measurement_preserves_previously_current_environment():
    from hypermesh_service.host_certification import enqueue_compact_cert_job
    store, device, _ = fixture()
    job = enqueue_compact_cert_job(store, tenant_id=device.tenant_id, device=device)
    result = await apply_job_result(store, device.tenant_id, job, passed=False,
                                    image_hash=None, environment_hash=A)
    assert result.status is JobStatus.FAILED
    current = store.devices_for(device.tenant_id)[device.id]
    assert current.path_b_state is PathBState.GREEN
    assert current.certified_environment_hash == A
    assert current.sell_state == device.sell_state
    assert certification_current(current)


def _active_commitment(store, device, now):
    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    lease = Lease(id=uuid.uuid4(), tenant_id=device.tenant_id,
        kind=LeaseKind.P1_HARDWARE, status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(), class_id=device.class_id, device_id=device.id,
        reserved_hours=1, billing_record_id=uuid.uuid4(), gross_cents=2500,
        created_at=now-timedelta(minutes=1), activated_at=now-timedelta(minutes=1))
    store.leases_for(device.tenant_id)[lease.id] = lease
    return lease


def test_private_eligibility_accepts_fresh_orm_state(app, monkeypatch):
    from hypermesh_service.models import HypermeshDevice
    from hypermesh_service.private_models.renter import host_ready
    from hypermesh_service.private_models import validation
    _, device, now = fixture(app)
    row = HypermeshDevice(id=device.id, tenant_id=device.tenant_id,
        class_id=device.class_id, lab=False, enrolled=True, archived_at=None,
        host_type="model", path_b_state="green",
        sell_state="selling", path_a={"intake_result": "accepted"},
        last_heartbeat_at=now, last_path_b_at=now,
        observed_environment_hash=A, certified_environment_hash=A)
    assert certification_current(row, now=now)
    target = {"class_id": device.class_id}
    host_ready(row, target)
    row.owner_close_requested_at = now
    with pytest.raises(HTTPException, match="no longer eligible"):
        host_ready(row, target)
    host_ready(row, target, already_claimed=True)

    row.lab = True
    monkeypatch.setattr(validation, "trusted_lab_ids", lambda tenant: {device.id})
    with pytest.raises(HTTPException, match="no longer ready"):
        validation.lab_ready(row, target)
    validation.lab_ready(row, target, already_claimed=True)
    row.path_b_state = "suspended"
    assert not certification_current(row, now=now)


@pytest.mark.asyncio
async def test_result_on_other_replica_loads_new_scorecard(app, program_client):
    store, device, now = fixture(app, CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    job = pending(store, device)[0]
    other = HypermeshStore(store._persist)
    assert not other.scorecards_for(device.tenant_id)
    program_client.envelopes[(device.class_id, job.catalog_id)] = {"decode_tok_s": 10.0}
    record_scorecard(store, device.tenant_id, device, catalog_id=job.catalog_id,
        environment_hash=A, certification_job_id=job.id, image_hash=A, runtime="nvidia",
        prompt_pack=job.suite_id, sample_ms=1000, decode_tok_s=10, sustained=False,
        thermal_c=40, image_ref=SEEDED_LLAMA_RUNTIME)
    with certification_slot(other, device):
        result = await apply_job_result(other, device.tenant_id, job,
            passed=True, image_hash=A, environment_hash=A, program=program_client)
    assert result.status is JobStatus.PASSED
    assert certification_current(other.devices_for(device.tenant_id)[device.id])


@pytest.mark.asyncio
async def test_scorecard_api_refreshes_other_replica_measurements(http_client, app, tenant_headers):
    store, device, now = fixture(app, CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    job = pending(store, device)[0]
    writer = HypermeshStore(store._persist)
    row = record_scorecard(writer, device.tenant_id, device, catalog_id=job.catalog_id,
        environment_hash=A, certification_job_id=job.id, image_hash=A, runtime="nvidia",
        prompt_pack=job.suite_id, sample_ms=1000, decode_tok_s=10, sustained=False,
        thermal_c=40, image_ref=SEEDED_LLAMA_RUNTIME)
    assert row.id not in store.scorecards_for(device.tenant_id)
    response = await http_client.get("/api/v1/hypermesh/scorecards", headers=tenant_headers)
    assert response.status_code == 200, response.text
    found = next(r for r in response.json() if r["id"] == str(row.id))
    assert found["certification_job_id"] == str(job.id)
    assert found["certification_fresh"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_status", ["paid", "starting", "active", "suspended"])
async def test_renewal_and_dispatch_observe_other_replica_lease(app, lease_status):
    from hypermesh_service.lab_pull_disk import next_agent_job
    store, device, now = fixture(app, CERT_MAX_AGE)
    other = HypermeshStore(store._persist)
    from hypermesh_service.domain.models import LeaseStatus
    lease = _active_commitment(store, device, now).model_copy(update={"status": LeaseStatus(lease_status)})
    store.leases_for(device.tenant_id)[lease.id] = lease
    await renew_if_due(other, device, now=now)
    assert not pending(other, device)
    # Queue a renewal while idle, then have the other replica fill the host.
    from hypermesh_service.domain.models import LeaseStatus
    store.leases_for(device.tenant_id)[lease.id] = lease.model_copy(update={"status": LeaseStatus.ENDED})
    await renew_if_due(other, device, now=now)
    assert len(pending(other, device)) == 1
    replacement = _active_commitment(store, device, now).model_copy(update={"status": LeaseStatus(lease_status)})
    store.leases_for(device.tenant_id)[replacement.id] = replacement
    assert next_agent_job(other, device) is None


@pytest.mark.asyncio
async def test_result_retry_resumes_failed_event_and_settlement(app, monkeypatch):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import LeaseStatus
    from hypermesh_service.events import CERT_PATH_B_FAILED_V1
    from hypermesh_service.host_certification import enqueue_compact_cert_job
    store, device, now = fixture(app)
    commitment = _active_commitment(store, device, now)
    job = enqueue_compact_cert_job(store, tenant_id=device.tenant_id, device=device)
    job = job.model_copy(update={"lease_id": commitment.id})
    store.jobs_for(device.tenant_id)[job.id] = job
    original_fail = leases.fail_lease
    interrupted = False
    async def interrupt_once(*args, **kwargs):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("event service unavailable")
        return await original_fail(*args, **kwargs)
    class Payment:
        calls = []
        async def uncharge_undelivered(self, **kwargs):
            self.calls.append(kwargs)
    payment = Payment()
    monkeypatch.setattr(leases, "fail_lease", interrupt_once)
    with pytest.raises(RuntimeError, match="event service"):
        await apply_job_result(store, device.tenant_id, job, passed=False,
            image_hash=None, environment_hash=A, payment=payment)
    recorded = store.jobs_for(device.tenant_id)[job.id]
    assert recorded.status is JobStatus.FAILED
    assert recorded.result_effects_completed_at is None
    assert recorded.lease_id == commitment.id
    assert store.leases_for(device.tenant_id)[commitment.id].status is LeaseStatus.ACTIVE
    other = HypermeshStore(store._persist)
    result = await apply_job_result(other, device.tenant_id, job, passed=False,
        image_hash=None, environment_hash=A, payment=payment)
    assert result.result_effects_completed_at is not None
    assert other.devices_for(device.tenant_id)[device.id].last_path_b_at == device.last_path_b_at
    assert other.leases_for(device.tenant_id)[commitment.id].status is LeaseStatus.FAILED
    assert len(payment.calls) == 1
    await apply_job_result(other, device.tenant_id, job, passed=False,
        image_hash=None, environment_hash=A, payment=payment)
    assert len(payment.calls) == 1


@pytest.mark.asyncio
async def test_inventory_lab_default_job_accepts_its_post_result_scorecard(app, program_client):
    from hypermesh_service.host_certification import enqueue_lab_envelope_job
    from hypermesh_service.scorecard import maybe_record_lab_envelope
    from hypermesh_service.cert_workload import agent_workload
    store, device, now = fixture(app)
    device = device.model_copy(update={"lab": True})
    store.devices_for(device.tenant_id)[device.id] = device
    job = enqueue_lab_envelope_job(store, tenant_id=device.tenant_id, device=device)
    assert job.catalog_id == CATALOG_LLAMA_8B
    workload = agent_workload(store, device, job)
    assert workload.file_hash and workload.image_ref
    result = await apply_job_result(store, device.tenant_id, job, passed=True,
        image_hash=workload.file_hash, environment_hash=A, program=program_client)
    assert result.status is JobStatus.PASSED
    current = store.devices_for(device.tenant_id)[device.id]
    kwargs = dict(catalog_id=job.catalog_id, environment_hash=A,
        certification_job_id=job.id, image_hash=workload.file_hash,
        runtime="nvidia", prompt_pack=job.suite_id, sample_ms=1000,
        decode_tok_s=10, sustained=True, thermal_c=40,
        image_ref=SEEDED_LLAMA_RUNTIME)
    row = record_scorecard(store, device.tenant_id, current, **kwargs)
    assert await maybe_record_lab_envelope(store, device.tenant_id, current, row, program=program_client)
    repeated = record_scorecard(store, device.tenant_id, current, **(kwargs | {"decode_tok_s": 100}))
    assert repeated.decode_tok_s == 10
    await renew_if_due(store, current, now=current.last_path_b_at+CERT_MAX_AGE, program=program_client)
    assert not pending(store, device)  # Age alone does not trigger renewal.
    # A later certificate or inventory change cannot authorize the old result.
    current = current.model_copy(update={"last_path_b_at": current.last_path_b_at+timedelta(seconds=1)})
    with pytest.raises(HTTPException):
        record_scorecard(store, device.tenant_id, current, **kwargs)


@pytest.mark.asyncio
async def test_interrupted_success_cannot_recertify_reverted_inventory(app, monkeypatch):
    from hypermesh_service import leases
    from hypermesh_service.host_certification import enqueue_lab_envelope_job
    from hypermesh_service.events import CERT_PATH_B_PASSED_V1
    store, device, _ = fixture(app)
    device = device.model_copy(update={"lab": True})
    store.devices_for(device.tenant_id)[device.id] = device
    job = enqueue_lab_envelope_job(store, tenant_id=device.tenant_id, device=device)
    original_finish = leases._finish_job_result_effects
    interrupted = False
    async def interrupt_once(*args, **kwargs):
        nonlocal interrupted
        if not interrupted:
            interrupted = True
            raise RuntimeError("publish interrupted")
        return await original_finish(*args, **kwargs)
    monkeypatch.setattr(leases, "_finish_job_result_effects", interrupt_once)
    with pytest.raises(RuntimeError, match="publish interrupted"):
        await apply_job_result(store, device.tenant_id, job, passed=True, image_hash=A, environment_hash=A)
    accepted = store.jobs_for(device.tenant_id)[job.id]
    assert accepted.result_effects_completed_at is None
    current = store.devices_for(device.tenant_id)[device.id]
    changed = observe_environment(current, B, now=accepted.completed_at+timedelta(seconds=1))
    reverted = observe_environment(changed, A, now=accepted.completed_at+timedelta(seconds=2))
    store.devices_for(device.tenant_id)[device.id] = reverted
    resumed = await apply_job_result(store, device.tenant_id, job, passed=True, image_hash=A, environment_hash=A)
    assert resumed.result_effects_completed_at is not None
    assert resumed.completed_at == accepted.completed_at
    current = store.devices_for(device.tenant_id)[device.id]
    assert current.certified_environment_hash is None
    assert not certification_current(current)


@pytest.mark.asyncio
async def test_certified_pair_reads_refresh_another_replicas_new_measurement(program_client):
    from hypermesh_service.certified_pairs import certified_device_catalog_pairs
    from hypermesh_service.host_certification import enqueue_compact_cert_job
    store, device, now = fixture(age=CERT_MAX_AGE)
    entry = store.catalog_for(device.tenant_id)[CATALOG_LLAMA_8B]
    store.catalog_for(device.tenant_id)[entry.id] = entry.model_copy(update={"certified": True})
    await renew_if_due(store, device, now=now)
    job = pending(store, device)[0]
    assert job.file_hash == entry.file_hash
    kwargs = dict(catalog_id=job.catalog_id, environment_hash=A,
        certification_job_id=job.id, image_hash=A, runtime="nvidia",
        prompt_pack=job.suite_id, sample_ms=1000, decode_tok_s=10,
        sustained=True, thermal_c=40, image_ref=SEEDED_LLAMA_RUNTIME)
    record_scorecard(store, device.tenant_id, device, **kwargs,
                     recorded_at=now-CERT_MAX_AGE-timedelta(hours=1))
    other = HypermeshStore(store._persist)
    assert not certified_device_catalog_pairs(other, device.tenant_id)
    record_scorecard(store, device.tenant_id, device, **kwargs)
    program_client.envelopes[(device.class_id, CATALOG_LLAMA_8B)] = {"decode_tok_s": 10}
    await apply_job_result(store, device.tenant_id, job, passed=True,
        image_hash=A, environment_hash=A, program=program_client)
    pairs = certified_device_catalog_pairs(other, device.tenant_id)
    assert [(d.id, e.id) for d, e in pairs] == [(device.id, CATALOG_LLAMA_8B)]
    current = store.devices_for(device.tenant_id)[device.id]
    cancelled = enqueue_compact_cert_job(store, tenant_id=current.tenant_id, device=current)
    assert cancelled.file_hash == entry.file_hash
    cancelled = cancelled.model_copy(update={
        "status": JobStatus.FAILED, "completed_at": datetime.now(UTC),
        "dispatch_skip_reason": "Certification assignment timed out",
    })
    store.jobs_for(device.tenant_id)[cancelled.id] = cancelled
    assert [(d.id, e.id) for d, e in certified_device_catalog_pairs(other, device.tenant_id)] == [
        (device.id, entry.id),
    ]
    retry = enqueue_compact_cert_job(store, tenant_id=current.tenant_id, device=current)
    failed = await apply_job_result(store, device.tenant_id, retry, passed=False,
                                    image_hash=None, environment_hash=A)
    assert failed.status is JobStatus.FAILED
    assert failed.file_hash == entry.file_hash
    fleet_result = failed.model_copy(update={
        "id": uuid.uuid4(), "status": JobStatus.PASSED, "runtime": entry.runtime,
        "lab_binding": {"fleet_plan_id": str(uuid.uuid4())},
        "completed_at": failed.completed_at + timedelta(seconds=1),
        "dispatch_skip_reason": None,
    })
    store.jobs_for(device.tenant_id)[fleet_result.id] = fleet_result
    assert not certified_device_catalog_pairs(other, device.tenant_id)
    assert certification_current(store.devices_for(device.tenant_id)[device.id])

@pytest.mark.asyncio
async def test_compact_assignment_retires_when_its_model_changes():
    from hypermesh_service.cert_workload import agent_workload

    store, device, now = fixture(age=CERT_MAX_AGE)
    await renew_if_due(store, device, now=now)
    original, = pending(store, device)
    catalog = store.catalog_for(device.tenant_id)
    entry = catalog[original.catalog_id]
    assert agent_workload(store, device, original).file_hash == original.file_hash == entry.file_hash

    new_hash = "sha256:" + "d" * 64
    catalog[entry.id] = entry.model_copy(update={"file_hash": new_hash})
    with pytest.raises(HTTPException, match="Certification model changed"):
        agent_workload(store, device, original)
    await renew_if_due(store, device, now=now + timedelta(seconds=1))
    replacement, = pending(store, device)
    assert replacement.id != original.id
    assert agent_workload(store, device, replacement).file_hash == replacement.file_hash == new_hash
    assert store.jobs_for(device.tenant_id)[original.id].dispatch_skip_reason == (
        "Certification inputs changed before completion"
    )




def test_closing_suspension_requires_durable_workload_release(app):
    from hypermesh_service.domain.models import LeaseStatus, CertJob
    from hypermesh_service.leases import revoke_lease_ticket
    from hypermesh_service.recertification import occupied_for_certification
    store, device, now = fixture(app)
    lease = _active_commitment(store, device, now).model_copy(
        update={"status": LeaseStatus.SUSPENDED, "close_requested_at": now})
    store.leases_for(device.tenant_id)[lease.id] = lease
    assert occupied_for_certification(store, device)
    revoke_lease_ticket(store, device.tenant_id, lease.id)
    assert occupied_for_certification(store, device)
    stop = CertJob(id=uuid.uuid4(), tenant_id=device.tenant_id, device_id=device.id,
        kind=JobKind.LEASE_STOP, lease_id=lease.id, created_at=now)
    store.jobs_for(device.tenant_id)[stop.id] = stop
    assert occupied_for_certification(store, device)
    store.jobs_for(device.tenant_id)[stop.id] = stop.model_copy(update={"status": JobStatus.FAILED})
    assert occupied_for_certification(store, device)
    store.jobs_for(device.tenant_id)[stop.id] = stop.model_copy(update={"status": JobStatus.PASSED})
    assert not occupied_for_certification(store, device)


@pytest.mark.asyncio
async def test_capable_without_sustained_envelope_falls_back_to_compact(app, program_client):
    from hypermesh_service.domain.models import DeviceHealth
    from hypermesh_service.sustained_certification import PROTOCOL
    store, device, now = fixture(app, CERT_MAX_AGE)
    path_a = dict(device.path_a or {})
    path_a["intake_result"] = "accepted"
    device = device.model_copy(update={
        "class_id": "nx-volume",
        "lab": False,
        "path_a": path_a,
        "path_b_state": PathBState.UNCERTIFIED,
        "certified_environment_hash": None,
    })
    store.devices_for(device.tenant_id)[device.id] = device
    store.device_health_for(device.tenant_id)[device.id] = DeviceHealth(
        device_id=device.id,
        tenant_id=device.tenant_id,
        certification_protocols=[PROTOCOL],
        received_at=now,
    )
    program_client.envelopes.clear()
    await renew_if_due(store, device, now=now, program=program_client)
    jobs = pending(store, device)
    assert len(jobs) == 1
    assert jobs[0].environment_hash == device.observed_environment_hash


async def test_renewal_scheduler_freezes_lab_assignment_and_can_publish(app, program_client):
    from hypermesh_service.lab_reports import binding_for_job
    from hypermesh_service.cert_workload import agent_workload
    from hypermesh_service.scorecard import maybe_record_lab_envelope
    store, device, now = fixture(app, CERT_MAX_AGE)
    device = device.model_copy(update={'lab':True})
    store.devices_for(device.tenant_id)[device.id] = device
    await renew_if_due(store, device, now=now, program=program_client)
    jobs = [j for j in store.jobs_for(device.tenant_id).values()
            if j.device_id == device.id and j.kind is JobKind.PATH_B and j.status is JobStatus.PENDING]
    assert len(jobs) == 1
    job = jobs[0]
    entry = store.catalog_for(device.tenant_id)[job.catalog_id]
    assert job.lab_binding == binding_for_job(device.tenant_id, device, entry)
    assert HypermeshStore(store._persist).jobs_for(device.tenant_id)[job.id].lab_binding == job.lab_binding
    workload = agent_workload(store, device, job)
    result = await apply_job_result(store, device.tenant_id, job, passed=True,
        image_hash=workload.file_hash, environment_hash=A, program=program_client)
    assert result.status is JobStatus.PASSED
    current = store.devices_for(device.tenant_id)[device.id]
    row = record_scorecard(store, device.tenant_id, current, catalog_id=job.catalog_id,
        environment_hash=A, certification_job_id=job.id, image_hash=workload.file_hash,
        runtime=entry.runtime, prompt_pack=job.suite_id, sample_ms=1000, decode_tok_s=10,
        sustained=True, thermal_c=40, image_ref=entry.image_ref)
    assert await maybe_record_lab_envelope(store, device.tenant_id, current, row, program=program_client)


@pytest.mark.asyncio
async def test_unknown_shape_can_benchmark_without_reenrollment(
        http_client, app, tenant_headers, monkeypatch):
    from hypermesh_service import certification_shape_registry as registry

    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    permit = False
    scheduled = []

    async def observe(tenant, shape):
        assert tenant == MARKETPLACE_TENANT_ID
        return shape.signature

    async def approved(tenant, signature):
        assert tenant == MARKETPLACE_TENANT_ID and signature.startswith("sha256:")
        return permit

    async def renew(store, device, **kwargs):
        scheduled.append(device.id)

    monkeypatch.setattr(registry, "observe", observe)
    monkeypatch.setattr(registry, "approved", approved)
    monkeypatch.setattr("hypermesh_service.recertification.renew_if_due", renew)
    url = "/api/v1/hypermesh/agent/heartbeat"
    payload = {"device_id": str(FYBER_AGX_DEVICE_ID), "environment_hash": A}
    first = await http_client.post(url, headers=headers, json={
        **payload, "hardware_shape": {"cpu": "ARM SoC", "gpus": ["integrated"], "memory_bytes": 64 << 30},
    })
    assert first.status_code == 200, first.text
    assert first.json()["hardware_shape_approved"] is False
    assert scheduled == [FYBER_AGX_DEVICE_ID]
    scheduled.clear()
    permit = True
    second = await http_client.post(url, headers=headers, json=payload)
    assert second.status_code == 200, second.text
    assert second.json()["hardware_shape_signature"] == first.json()["hardware_shape_signature"]
    assert second.json()["hardware_shape_approved"] is True
    assert scheduled == [FYBER_AGX_DEVICE_ID]
