"""Replica retries and superseded private starts cannot strand host work."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from hypermesh_service.domain.models import CertJob, JobKind, JobResultBody, JobStatus
from hypermesh_service.interfaces.api import routes
from hypermesh_service.private_models import poll_claim, renter, validation
from hypermesh_service.store import HypermeshStore


@pytest.mark.parametrize("activation_outage", [False, True])
async def test_result_retry_refreshes_completed_job_from_another_replica(
    monkeypatch, activation_outage
):
    tenant, device, job_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    pending = CertJob(
        id=job_id,
        tenant_id=tenant,
        device_id=device,
        kind="lease_start",
        lease_id=uuid.uuid4(),
        source_ref=f"hmblob:{uuid.uuid4()}",
        created_at=datetime.now(UTC),
    )
    completed = pending.model_copy(
        update={"status": JobStatus.PASSED, "image_hash": "sha256:" + "a" * 64}
    )
    jobs = {job_id: pending}

    def reload(*args, **kwargs):
        jobs[job_id] = completed

    store = SimpleNamespace(
        jobs_for=lambda tenant: jobs,
        jobs={tenant: jobs},
        reload_host_eligibility=reload,
    )
    monkeypatch.setattr(poll_claim, "acquire", AsyncMock(return_value=True))
    monkeypatch.setattr(poll_claim, "live", AsyncMock(return_value=True))
    monkeypatch.setattr(poll_claim, "release", AsyncMock())
    monkeypatch.setenv("HYPERMESH_MODEL_RENTER_ENABLED", "1")
    from hypermesh_service.payment_client import FakePaymentClient
    payment = FakePaymentClient()
    monkeypatch.setattr(routes, "_payment", lambda request: payment)
    monkeypatch.setattr(routes, "_store", lambda request: store)
    monkeypatch.setattr(routes, "require_tenant_id", lambda request: tenant)
    monkeypatch.setattr(routes, "_require_device_auth", AsyncMock())
    monkeypatch.setattr(validation, "lab_result", AsyncMock(return_value=None))
    authorize = AsyncMock(
        side_effect=AssertionError("Completed retry must not request new authority")
    )
    monkeypatch.setattr(renter, "authorize_lease", authorize)
    monkeypatch.setattr(renter, "result_job", AsyncMock(return_value=completed))
    activate = AsyncMock(
        side_effect=[HTTPException(503, "Temporary authority outage"), None]
        if activation_outage
        else None
    )
    monkeypatch.setattr(routes, "maybe_activate_lease", activate)
    if activation_outage:
        with pytest.raises(HTTPException) as outage:
            await routes.agent_job_result(
                SimpleNamespace(),
                job_id,
                JobResultBody(passed=True, image_hash=completed.image_hash),
            )
        assert outage.value.status_code == 503
    assert (
        await routes.agent_job_result(
            SimpleNamespace(),
            job_id,
            JobResultBody(passed=True, image_hash=completed.image_hash),
        )
        == completed
    )
    authorize.assert_not_called()
    assert activate.call_args.args == (store, tenant, completed.lease_id)
    assert callable(activate.call_args.kwargs["reauthenticate"])
    assert activate.call_args.kwargs["payment"] is payment
    assert activate.await_count == (2 if activation_outage else 1)
    with pytest.raises(HTTPException) as error:
        await routes.agent_job_result(
            SimpleNamespace(), job_id, JobResultBody(passed=False)
        )
    assert error.value.status_code == 409


async def test_invalid_private_start_is_retired_and_stop_can_dispatch(monkeypatch):
    tenant, device_id = uuid.uuid4(), uuid.uuid4()
    device = SimpleNamespace(id=device_id, tenant_id=tenant)
    start = CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant,
        device_id=device_id,
        kind="lease_start",
        source_ref=f"hmblob:{uuid.uuid4()}",
        created_at=datetime.now(UTC),
    )
    stop = start.model_copy(
        update={"id": uuid.uuid4(), "kind": JobKind.LEASE_STOP, "source_ref": None}
    )
    store = HypermeshStore()
    jobs = store.jobs_for(tenant)
    jobs[start.id] = start
    jobs[stop.id] = stop
    monkeypatch.setattr(poll_claim, "acquire", AsyncMock(return_value=True))
    monkeypatch.setattr(poll_claim, "live", AsyncMock(return_value=True))
    monkeypatch.setattr(poll_claim, "release", AsyncMock())
    monkeypatch.setenv("HYPERMESH_MODEL_RENTER_ENABLED", "1")
    monkeypatch.setattr(routes, "_store", lambda request: store)
    monkeypatch.setattr(routes, "_require_device_auth", AsyncMock(return_value=device))
    monkeypatch.setattr(validation, "next_lab_job", AsyncMock(return_value=None))
    monkeypatch.setattr(renter, "refresh_device_jobs", AsyncMock())
    monkeypatch.setattr(
        routes,
        "next_agent_job",
        lambda store, device: next(
            (j for j in jobs.values() if j.status == JobStatus.PENDING), None
        ),
    )
    monkeypatch.setattr(
        renter,
        "renter_workload",
        AsyncMock(side_effect=HTTPException(409, "Lease refunded")),
    )
    monkeypatch.setattr(routes, "agent_workload", lambda store, device, job: job)
    assert await routes.agent_pull_job(SimpleNamespace(), device_id) == stop
    assert jobs[start.id].status == JobStatus.FAILED


async def test_one_authenticated_device_cannot_overlap_model_polls(monkeypatch):
    import asyncio

    tenant, device_id = uuid.uuid4(), uuid.uuid4()
    device = SimpleNamespace(id=device_id, tenant_id=tenant)
    job = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device_id,
        kind="lease_start", lease_id=uuid.uuid4(), source_ref=f"hmblob:{uuid.uuid4()}",
        created_at=datetime.now(UTC))
    monkeypatch.setattr(poll_claim, "acquire", AsyncMock(return_value=True))
    monkeypatch.setattr(poll_claim, "live", AsyncMock(return_value=True))
    monkeypatch.setattr(poll_claim, "release", AsyncMock())
    monkeypatch.setenv("HYPERMESH_MODEL_RENTER_ENABLED", "1")
    store = HypermeshStore()
    monkeypatch.setattr(routes, "_store", lambda request: store)
    monkeypatch.setattr(routes, "_require_device_auth", AsyncMock(return_value=device))
    monkeypatch.setattr(validation, "next_lab_job", AsyncMock(return_value=None))
    monkeypatch.setattr(renter, "refresh_device_jobs", AsyncMock())
    monkeypatch.setattr(routes, "next_agent_job", lambda *args: job)
    entered, release = asyncio.Event(), asyncio.Event()
    async def remote(*args):
        entered.set()
        await release.wait()
        return job.to_agent_job()
    monkeypatch.setattr(renter, "renter_workload", remote)
    first = asyncio.create_task(routes.agent_pull_job(SimpleNamespace(), device_id))
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        with pytest.raises(HTTPException) as limited:
            await routes.agent_pull_job(SimpleNamespace(), device_id)
        assert limited.value.status_code == 429
    finally:
        release.set()
        completed = await asyncio.wait_for(first, timeout=5)
    assert completed.job_id == job.id
    assert (await routes.agent_pull_job(SimpleNamespace(), device_id)).job_id == job.id


async def test_wrong_private_result_hash_leaves_job_pending_for_corrected_retry(monkeypatch):
    tenant, device = uuid.uuid4(), uuid.uuid4()
    job = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device,
        kind="lease_start", lease_id=uuid.uuid4(), source_ref=f"hmblob:{uuid.uuid4()}",
        created_at=datetime.now(UTC), file_hash="sha256:" + "a" * 64)
    store = SimpleNamespace(jobs={tenant: {job.id: job}})
    monkeypatch.setenv("HYPERMESH_MODEL_RENTER_ENABLED", "1")
    monkeypatch.setattr(routes, "_store", lambda request: store)
    monkeypatch.setattr(routes, "require_tenant_id", lambda request: tenant)
    monkeypatch.setattr(routes, "_require_device_auth", AsyncMock())
    monkeypatch.setattr(validation, "lab_result", AsyncMock(return_value=None))
    monkeypatch.setattr(renter, "result_job", AsyncMock(return_value=job))
    authorize = AsyncMock(return_value=(None, SimpleNamespace(target={"file_sha256": "a" * 64}), None))
    monkeypatch.setattr(renter, "authorize_lease", authorize)
    applied = AsyncMock(return_value=job.model_copy(update={"status": JobStatus.PASSED}))
    monkeypatch.setattr(routes, "apply_job_result", applied)
    monkeypatch.setattr(routes, "_payment", lambda request: None)
    monkeypatch.setattr(routes, "_program", lambda request: None)
    for value in [None, "sha256:" + "b" * 64]:
        with pytest.raises(HTTPException) as rejected:
            await routes.agent_job_result(SimpleNamespace(), job.id, JobResultBody(passed=True, image_hash=value))
        assert rejected.value.status_code == 409
        assert store.jobs[tenant][job.id].status == JobStatus.PENDING
        applied.assert_not_called()
        authorize.assert_not_called()
    result = await routes.agent_job_result(SimpleNamespace(), job.id,
        JobResultBody(passed=True, image_hash="sha256:" + "a" * 64))
    assert result.status == JobStatus.PASSED
    applied.assert_awaited_once()


@pytest.mark.parametrize("first_passed", [True, False])
async def test_losing_private_result_has_no_lifecycle_side_effects(monkeypatch, first_passed):
    from host_fixture import FYBER_AGX_DEVICE_ID
    from hypermesh_service import leases
    from hypermesh_service.seed import MARKETPLACE_TENANT_ID
    from hypermesh_service.store import HypermeshStore, new_seeded_store

    first = new_seeded_store()
    tenant = MARKETPLACE_TENANT_ID
    pending = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=FYBER_AGX_DEVICE_ID,
        kind="lease_start", lease_id=uuid.uuid4(), source_ref=f"hmblob:{uuid.uuid4()}",
        file_hash="sha256:" + "a" * 64, created_at=datetime.now(UTC))
    first.jobs_for(tenant)[pending.id] = pending
    second = HypermeshStore(persist=first._persist)
    activation = AsyncMock()
    monkeypatch.setattr(leases, "maybe_activate_lease", activation)
    winner = await leases.apply_job_result(first, tenant, pending, passed=first_passed, image_hash="sha256:" + "a" * 64)
    loser = await leases.apply_job_result(second, tenant, pending, passed=not first_passed, image_hash="sha256:" + "a" * 64)
    assert loser.status == winner.status
    assert loser.image_hash == winner.image_hash
    assert activation.await_count == (1 if first_passed else 0)
    assert first._persist.load_rows("jobs", tenant)[str(pending.id)]["status"] == winner.status
