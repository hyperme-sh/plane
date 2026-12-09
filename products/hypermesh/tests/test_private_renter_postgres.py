"""Private model selection attaches to the existing P1 checkout, with fresh scoped authority."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from hypermesh_service.domain.models import JobResultBody, Lease
from hypermesh_service.models import (
    HypermeshDevice,
    HypermeshDeviceHealth,
    HypermeshJob,
    HypermeshLease,
)
from hypermesh_service.private_models import renter, validation
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_private_model_upload_postgres import BASE
from test_private_model_upload_postgres import plane as plane  # noqa: PLC0414
from test_private_validation_postgres import lab as lab  # noqa: PLC0414
from test_private_validation_postgres import planned

pytestmark = pytest.mark.integration


@pytest.fixture
async def placement(lab, monkeypatch):
    client, maker, headers, tenant, _revision, lab_device, remote, member = lab
    monkeypatch.setenv("HYPERMESH_MODEL_RENTER_ENABLED", "1")
    monkeypatch.setattr(renter, "admission_client", validation.admission_client)
    client._transport.app.include_router(renter.router, prefix="/api/v1")
    row, _, _ = await planned(lab)
    request = SimpleNamespace(
        headers=headers, app=client._transport.app, state=SimpleNamespace()
    )
    await validation.lab_result(
        request,
        uuid.UUID(row["lab_job_id"]),
        JobResultBody(
            passed=True,
            image_hash="sha256:" + "a" * 64,
            device_id=lab_device.id,
            egress_ok=True,
            egress_reason="no_egress_observed",
        ),
    )
    remote.rows[row["validation_id"]]["status"] = "allowed"
    device_id, lease_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    async with maker() as session:
        session.add(
            HypermeshDevice(
                id=device_id,
                tenant_id=tenant,
                class_id="agx-large",
                host_org_id=uuid.uuid4(),
                serial=str(device_id),
                path_a={"intake_result": "accepted", "sku": "test", "vendor": "test", "module": "test", "identity": "test"},
                path_b_state="green",
                loaded_instance_state="none",
                lab=False,
                enrolled=True,
                host_type="model",
                sell_state="selling",
                last_heartbeat_at=now,
                created_at=now,
            )
        )
        await session.flush()
        session.add(
            HypermeshDeviceHealth(
                device_id=device_id,
                tenant_id=tenant,
                received_at=now,
                disk_free_bytes=100000000000,
            )
        )
        session.add(
            HypermeshLease(
                id=lease_id,
                tenant_id=tenant,
                kind="p1_hardware",
                status="offered",
                renter_user_id=member,
                class_id="agx-large",
                device_id=device_id,
                reserved_hours=1,
                purpose="renter",
                created_at=now,
            )
        )
        await session.commit()
    from hypermesh_service.interfaces.api import routes as api

    selected = SimpleNamespace(id=device_id, tenant_id=tenant, class_id="agx-large")
    monkeypatch.setattr(api, "_require_device_auth", AsyncMock(return_value=selected))
    return lab, row, lease_id, selected


async def attach(placement):
    lab, scope, lease_id, _ = placement
    client, _, headers, _, revision, _, _, _ = lab
    response = await client.post(
        f"{BASE}/{revision}/placements",
        headers=headers,
        json={"validation_id": scope["validation_id"], "lease_id": str(lease_id)},
    )
    assert response.status_code == 200, response.text
    return response.json()


async def test_attach_is_immutable_idempotent_and_only_paid_job_gets_grants(placement):
    lab, scope, lease_id, device = placement
    client, maker, headers, tenant, revision, _, remote, _ = lab
    attached = await attach(placement)
    assert await attach(placement) == attached
    async with maker() as session:
        saved = await session.get(HypermeshLease, lease_id)
        assert saved.private_model["target"] == scope["target"]
        pin = saved.private_model
    with pytest.raises(HTTPException) as error:
        await renter.authorize_lease(tenant, lease_id)
    assert error.value.status_code == 409
    from hypermesh_service.leases import _enqueue_lease_start
    from hypermesh_service.persist import _lease_from_row, dump_for_persist
    from hypermesh_service.store import HypermeshStore

    model = Lease(
        id=lease_id,
        tenant_id=tenant,
        kind="p1_hardware",
        status="starting",
        renter_user_id=lab[-1],
        class_id="agx-large",
        device_id=device.id,
        reserved_hours=1,
        created_at=datetime.now(UTC),
        private_model=pin,
    )
    restored = _lease_from_row(dump_for_persist(model))
    assert (
        restored.private_model == pin and "private_model" not in restored.model_dump()
    )
    store = HypermeshStore()
    job = _enqueue_lease_start(store, restored)
    assert (
        job.source_ref == f"hmblob:{revision}"
        and job.catalog_id == f"private-{uuid.UUID(scope['validation_id']).hex}"
    )
    async with maker() as session:
        saved = await session.get(HypermeshLease, lease_id)
        saved.status = "starting"
        session.add(HypermeshJob(**job.model_dump()))
        await session.commit()
    payload = await renter.renter_workload(device, job)
    assert (
        payload.backend == "cuda-jetson"
        and payload.model_configuration["context_tokens"] == 4096
    )
    path = f"/api/v1/hypermesh/agent/jobs/{job.id}/model-grant"
    assert (
        await client.post(path, headers=headers, json={"revision_id": str(revision)})
    ).status_code == 200
    # A refreshed grant mid-download runs with little free disk left.
    from hypermesh_service.models import HypermeshDeviceHealth

    async with maker() as session:
        health = await session.scalar(
            select(HypermeshDeviceHealth).where(HypermeshDeviceHealth.device_id == device.id)
        )
        health.disk_free_bytes = 1
        await session.commit()
    assert (
        await client.post(path, headers=headers, json={"revision_id": str(revision)})
    ).status_code == 200
    remote.rows[scope["validation_id"]]["status"] = "revoked"
    assert (
        await client.post(path, headers=headers, json={"revision_id": str(revision)})
    ).status_code == 409


async def test_pending_human_hold_and_wrong_class_cannot_attach(placement):
    lab, scope, _, device = placement
    client, maker, headers, _, revision, _, remote, _ = lab
    remote.rows[scope["validation_id"]]["status"] = "hold"
    response = await client.post(
        f"{BASE}/{revision}/placements",
        headers=headers,
        json={"validation_id": scope["validation_id"], "lease_id": str(placement[2])},
    )
    assert response.status_code == 409
    remote.rows[scope["validation_id"]]["status"] = "allowed"
    async with maker() as session:
        saved = await session.get(HypermeshDevice, device.id)
        saved.class_id = "nx-volume"
        await session.commit()
    response = await client.post(
        f"{BASE}/{revision}/placements",
        headers=headers,
        json={"validation_id": scope["validation_id"], "lease_id": str(placement[2])},
    )
    assert response.status_code == 409


async def test_database_refuses_retarget_and_stale_lifecycle_writer_preserves_pin(
    placement, migrated_postgres
):
    lab, _, lease_id, _ = placement
    _, maker, _, tenant, _, _, _, _ = lab
    await attach(placement)
    async with maker() as session:
        with pytest.raises(DBAPIError, match="immutable"):
            await session.execute(
                text("UPDATE hypermesh_leases SET private_model = NULL WHERE id = :id"),
                {"id": lease_id},
            )
        await session.rollback()
        saved = await session.get(HypermeshLease, lease_id)
        expected = saved.private_model
    from hypermesh_service.persist import SqlPersistSession

    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        payload = persist.load_rows("leases", tenant, strict=True)[str(lease_id)]
        payload["private_model"] = None
        payload["status"] = "paid"
        persist.upsert("leases", tenant, lease_id, payload)
    finally:
        persist._engine.dispose()
    async with maker() as session:
        saved = await session.get(HypermeshLease, lease_id)
        assert saved.private_model == expected and saved.status == "paid"


@pytest.mark.parametrize(
    "change",
    ["completed_job", "owner_disabled", "inspection_changed", "runtime_changed"],
)
async def test_changed_authority_cannot_dispatch_or_sign_private_job(
    placement, change, monkeypatch
):
    import json

    from controlplane_db.models import User
    from hypermesh_service.leases import _enqueue_lease_start
    from hypermesh_service.models import HypermeshModelRevision
    from hypermesh_service.persist import _lease_from_row, dump_for_persist
    from hypermesh_service.store import HypermeshStore

    lab, _scope, lease_id, device = placement
    _, maker, _, tenant, revision, _, _, member = lab
    await attach(placement)
    async with maker() as session:
        lease = await session.get(HypermeshLease, lease_id)
        lease.status = "starting"
        model = _lease_from_row(
            dump_for_persist(
                Lease(
                    id=lease_id,
                    tenant_id=tenant,
                    kind="p1_hardware",
                    status="starting",
                    renter_user_id=member,
                    class_id="agx-large",
                    device_id=device.id,
                    reserved_hours=1,
                    created_at=datetime.now(UTC),
                    private_model=lease.private_model,
                )
            )
        )
        job = _enqueue_lease_start(HypermeshStore(), model)
        session.add(HypermeshJob(**job.model_dump()))
        await session.commit()
    await renter.authorize_lease(tenant, lease_id, job_id=job.id, device_id=device.id)
    async with maker() as session:
        if change == "completed_job":
            saved = await session.get(HypermeshJob, job.id)
            saved.status = "passed"
        elif change == "owner_disabled":
            saved = await session.get(User, member)
            saved.is_active = False
        elif change == "inspection_changed":
            saved = await session.get(HypermeshModelRevision, revision)
            saved.inspection = {}
        else:
            profiles = json.loads(
                __import__("os").environ["HYPERMESH_MODEL_RUNTIME_PROFILES"]
            )
            profiles[0]["configuration"]["context_tokens"] = 2048
            monkeypatch.setenv("HYPERMESH_MODEL_RUNTIME_PROFILES", json.dumps(profiles))
        await session.commit()
    with pytest.raises(HTTPException):
        await renter.authorize_lease(
            tenant, lease_id, job_id=job.id, device_id=device.id
        )


async def test_payment_binding_waits_for_attachment_then_freezes_selected_pin(
    placement, migrated_postgres
):
    import asyncio

    from hypermesh_service.persist import SqlPersistSession

    lab, scope, lease_id, _ = placement
    _, maker, _, tenant, _, _, _, _ = lab
    billing = uuid.uuid4()
    async with maker() as session:
        row = await session.get(HypermeshLease, lease_id)
        row.billing_record_id = billing
        await session.commit()
    persist = SqlPersistSession.from_url(migrated_postgres)
    async with maker() as session:
        row = await session.get(HypermeshLease, lease_id, with_for_update=True)
        task = asyncio.create_task(
            asyncio.to_thread(persist.claim_payment_binding, tenant, billing)
        )
        await asyncio.sleep(0.05)
        assert not task.done()
        row.private_model = {
            "validation_id": scope["validation_id"],
            "target_sha256": scope["target_sha256"],
            "target": scope["target"],
        }
        await session.commit()
    await asyncio.wait_for(task, 3)
    try:
        saved = persist.load_rows("leases", tenant, strict=True)[str(lease_id)]
        assert (
            saved["status"] == "paid"
            and saved["private_model"]["validation_id"] == scope["validation_id"]
        )
    finally:
        persist._engine.dispose()


async def test_stale_disk_telemetry_keeps_private_start_retryable(placement):
    from datetime import timedelta

    lab, _, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    await attach(placement)
    async with maker() as session:
        lease = await session.get(HypermeshLease, lease_id)
        lease.status = "starting"
        health = await session.get(HypermeshDeviceHealth, device.id)
        health.received_at = datetime.now(UTC) - timedelta(minutes=10)
        await session.commit()
    with pytest.raises(HTTPException) as error:
        await renter.authorize_lease(tenant, lease_id)
    assert error.value.status_code == 503
    async with maker() as session:
        health = await session.get(HypermeshDeviceHealth, device.id)
        health.received_at = datetime.now(UTC)
        await session.commit()
    await renter.authorize_lease(tenant, lease_id)


async def test_loaded_private_lease_does_not_reserve_download_space_twice(placement):
    lab, _scope, lease_id, device = placement
    _, maker, _, tenant, _, _, remote, _ = lab
    await attach(placement)
    async with maker() as session:
        lease = await session.get(HypermeshLease, lease_id)
        lease.status = "starting"
        health = await session.get(HypermeshDeviceHealth, device.id)
        health.disk_free_bytes = 0
        await session.commit()
    # Results, activation and renewals still validate authority and readiness.
    await renter.authorize_lease(tenant, lease_id, require_download=False)
    with pytest.raises(HTTPException) as insufficient:
        await renter.authorize_lease(tenant, lease_id)
    assert insufficient.value.status_code == 503
    remote.rows[placement[1]["validation_id"]]["status"] = "revoked"
    with pytest.raises(HTTPException):
        await renter.authorize_lease(tenant, lease_id, require_download=False)


async def test_device_poll_is_bounded_and_refreshes_completed_start_on_other_replica(placement):
    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.store import HypermeshStore
    lab, _scope, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    jobs = [CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
        lease_id=lease_id, kind="lease_start", created_at=datetime.now(UTC)) for _ in range(105)]
    other = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=uuid.uuid4(),
        kind="lease_stop", created_at=datetime.now(UTC))
    async with maker() as session:
        session.add_all([HypermeshJob(**job.model_dump()) for job in [*jobs, other]])
        await session.commit()
    stale = HypermeshStore()
    await renter.refresh_device_jobs(stale, device)
    assert len(stale.jobs_for(tenant)) == 100
    assert other.id not in stale.jobs_for(tenant)
    assert all(job.device_id == device.id for job in stale.jobs_for(tenant).values())
    latest = jobs[-1]
    stale.jobs.setdefault(tenant, {})[latest.id] = latest
    async with maker() as session:
        saved = await session.get(HypermeshJob, latest.id)
        saved.status, saved.image_hash = "passed", "sha256:" + "a" * 64
        await session.commit()
    completed = await renter.refresh_start_job(stale, tenant, lease_id)
    assert completed.id == latest.id and completed.status == "passed"
    assert stale.jobs_for(tenant)[latest.id].status == "passed"


async def test_private_result_retry_uses_the_same_hash_normalization(placement, monkeypatch, payment_client):
    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.interfaces.api import routes as api
    from hypermesh_service.store import HypermeshStore
    lab, _, lease_id, device = placement
    client, maker, headers, tenant, revision, _, _, _ = lab
    job = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
        lease_id=lease_id, kind="lease_start", status="passed",
        source_ref=f"hmblob:{revision}", image_hash="sha256:" + "a" * 64,
        created_at=datetime.now(UTC))
    async with maker() as session:
        session.add(HypermeshJob(**job.model_dump()))
        await session.commit()
    monkeypatch.setattr(api, "_store", lambda request: HypermeshStore())
    client._transport.app.state.payment_client = payment_client
    activation = AsyncMock()
    monkeypatch.setattr(api, "maybe_activate_lease", activation)
    request = SimpleNamespace(headers=headers, app=client._transport.app, state=SimpleNamespace())
    result = await api.agent_job_result(request, job.id, JobResultBody(
        passed=True, device_id=device.id, image_hash="  " + job.image_hash + "  "))
    assert result.id == job.id
    assert activation.await_count == 1


async def test_payment_callback_has_one_cross_replica_owner_and_releases_for_retry(
    placement, migrated_postgres, monkeypatch
):
    import asyncio

    from controlplane_events.payloads.payment_events import PaymentSucceededPayload
    from hypermesh_service import leases
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    lab, _, _, _ = placement
    tenant = lab[3]
    billing = uuid.uuid4()
    payload = PaymentSucceededPayload(tenant_id=tenant, billing_record_id=billing)
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker
    def persist():
        engine = create_engine(migrated_postgres, pool_size=1, max_overflow=0, pool_timeout=0.2)
        return SqlPersistSession(sessionmaker(engine, expire_on_commit=False), engine)
    persist_a, persist_b = persist(), persist()
    stores = [HypermeshStore(), HypermeshStore()]
    for store, persist in zip(stores, (persist_a, persist_b), strict=True):
        store._persist = persist
        monkeypatch.setattr(store, "reload_host_eligibility", lambda *a, **kw: None)
    entered, release = asyncio.Event(), asyncio.Event()
    calls = []

    async def owned(store, _payload, _payment):
        calls.append(store)
        assert store._persist._engine.pool.checkedout() == 0
        await store.claim_payment_binding(tenant, billing)
        entered.set()
        await release.wait()
        raise ValueError("allocation contention")

    monkeypatch.setattr(leases, "_apply_owned_payment_succeeded", owned)
    try:
        winner = asyncio.create_task(leases.apply_payment_succeeded(stores[0], payload))
        await asyncio.wait_for(entered.wait(), 3)
        assert await leases.apply_payment_succeeded(stores[1], payload) is None
        assert calls == [stores[0]]
        release.set()
        with pytest.raises(ValueError, match="allocation contention"):
            await winner
        with pytest.raises(ValueError, match="allocation contention"):
            await leases.apply_payment_succeeded(stores[1], payload)
        assert calls == stores
    finally:
        persist_a._engine.dispose()
        persist_b._engine.dispose()


async def test_bounded_device_poll_prioritizes_operational_jobs_over_cert_backlog(placement):
    from datetime import timedelta

    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.store import HypermeshStore

    lab, _, _, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    jobs = [CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
        kind="lab_pull", created_at=datetime.now(UTC) - timedelta(days=1)) for _ in range(105)]
    stop = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
        kind="lease_stop", created_at=datetime.now(UTC))
    async with maker() as session:
        session.add_all(HypermeshJob(**job.model_dump()) for job in [*jobs, stop])
        await session.commit()
    store = HypermeshStore()
    await renter.refresh_device_jobs(store, device)
    assert len(store.jobs_for(tenant)) == 100
    assert stop.id in store.jobs_for(tenant)


async def test_attachment_cancels_ordinary_start_and_stale_replica_cannot_reuse_it(placement):
    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.leases import (
        _enqueue_lease_start,
        enqueue_lease_start_when_fresh,
    )
    from hypermesh_service.store import HypermeshStore

    lab, scope, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    ordinary = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
        lease_id=lease_id, kind="lease_start", created_at=datetime.now(UTC))
    async with maker() as session:
        session.add(HypermeshJob(**ordinary.model_dump()))
        await session.commit()
    await attach(placement)
    async with maker() as session:
        assert (await session.get(HypermeshJob, ordinary.id)).status == "failed"
        lease = await session.get(HypermeshLease, lease_id)
        model = Lease.model_validate({c.key: getattr(lease, c.key) for c in lease.__table__.columns})
    stale = HypermeshStore()
    stale.jobs.setdefault(tenant, {})[ordinary.id] = ordinary
    private = _enqueue_lease_start(stale, model)
    assert private.id != ordinary.id
    assert private.source_ref == f"hmblob:{scope['target']['revision_id']}"
    assert private.file_hash == f"sha256:{scope['target']['file_sha256']}"
    assert (await enqueue_lease_start_when_fresh(stale, model)).id == private.id


async def test_renter_attachment_and_authorization_release_pool_during_authority(lab, placement, monkeypatch):
    fixture, _scope, lease_id, _device = placement
    _, maker, _, tenant, revision, _, remote, _ = fixture
    original = remote.get
    calls = []
    async def get(path):
        async with maker() as session:
            from hypermesh_service.models import HypermeshModelRevision
            assert await session.get(HypermeshModelRevision, revision) is not None
        calls.append(path)
        return await original(path)
    monkeypatch.setattr(remote, "get", get)
    await attach(placement)
    async with maker() as session:
        row = await session.get(HypermeshLease, lease_id)
        row.status = "starting"
        await session.commit()
    await renter.authorize_lease(tenant, lease_id, require_download=False)
    assert len(calls) == 2


async def test_activation_refresh_ignores_newer_ordinary_and_mismatched_private_starts(placement):
    from datetime import timedelta

    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.leases import _enqueue_lease_start
    from hypermesh_service.store import HypermeshStore

    lab, _scope, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    await attach(placement)
    async with maker() as session:
        row = await session.get(HypermeshLease, lease_id)
        lease = Lease.model_validate({c.key: getattr(row, c.key) for c in row.__table__.columns})
    pinned = _enqueue_lease_start(HypermeshStore(), lease).model_copy(update={"status": "failed"})
    ordinary = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id, lease_id=lease_id,
        kind="lease_start", status="passed", image_hash="sha256:" + "a" * 64,
        created_at=pinned.created_at + timedelta(seconds=1))
    changed = pinned.model_copy(update={"id": uuid.uuid4(), "status": "passed",
        "image_ref": "ghcr.io/wrong@sha256:" + "b" * 64,
        "created_at": pinned.created_at + timedelta(seconds=2)})
    async with maker() as session:
        session.add_all(HypermeshJob(**job.model_dump()) for job in (pinned, ordinary, changed))
        await session.commit()
    loaded = await renter.refresh_start_job(HypermeshStore(), tenant, lease_id,
        private_model=lease.private_model, device_id=device.id)
    assert loaded.id == pinned.id and loaded.status == "failed"
    cache = HypermeshStore()
    cache.leases.setdefault(tenant, {})[lease_id] = lease
    cache.jobs.setdefault(tenant, {}).update({job.id: job for job in (ordinary, changed, pinned)})
    assert cache.lease_start_job(tenant, lease_id).id == pinned.id


async def test_operator_start_refreshes_private_pin_cached_before_attachment(placement, migrated_postgres, monkeypatch):
    from hypermesh_service.domain.models import JobCreate
    from hypermesh_service.interfaces.api import routes as api
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    lab, scope, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    async with maker() as session:
        row = await session.get(HypermeshLease, lease_id)
        stale = Lease.model_validate({c.key: getattr(row, c.key) for c in row.__table__.columns})
    await attach(placement)
    persist = SqlPersistSession.from_url(migrated_postgres)
    store = HypermeshStore()
    store.leases.setdefault(tenant, {})[lease_id] = stale
    store._persist = persist
    monkeypatch.setattr(store, "devices_for", lambda tenant: {})
    monkeypatch.setattr(api, "_store", lambda request: store)
    monkeypatch.setattr(api, "require_device_owner", AsyncMock(return_value=(tenant, None, device)))
    monkeypatch.setattr(api, "_refuse_banned_device", AsyncMock(return_value=None))
    try:
        job = await api.schedule_job(SimpleNamespace(), JobCreate(kind="lease_start", device_id=device.id, lease_id=lease_id))
        assert job.source_ref == f"hmblob:{scope['target']['revision_id']}"
        assert job.file_hash == f"sha256:{scope['target']['file_sha256']}"
        assert store.leases_for(tenant)[lease_id].private_model is not None
    finally:
        persist._engine.dispose()


async def test_poll_claim_spans_replicas_releases_pool_and_fences_old_owner(placement):
    from datetime import timedelta
    from hypermesh_service.models import HypermeshModelPollClaim
    from hypermesh_service.private_models import poll_claim

    lab, _, _, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    first, second = uuid.uuid4(), uuid.uuid4()
    assert await poll_claim.acquire(device, first)
    assert not await poll_claim.acquire(device, second)
    # The one-connection pool remains available while a remote poll is in flight.
    async with maker() as session:
        row = await session.get(HypermeshModelPollClaim, (tenant, device.id))
        row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    assert not await poll_claim.live(device, first)
    assert await poll_claim.acquire(device, second)
    await poll_claim.release(device, first)
    assert await poll_claim.live(device, second)
    await poll_claim.release(device, second)
    assert not await poll_claim.live(device, second)


async def test_expired_payment_claim_recovers_without_old_owner_deleting_new_claim(placement, migrated_postgres):
    from sqlalchemy import create_engine, text
    from sqlalchemy.orm import sessionmaker
    from hypermesh_service.models import HypermeshPaymentCallbackClaim
    from hypermesh_service.persist import SqlPersistSession
    tenant, billing = placement[0][3], uuid.uuid4()
    engine = create_engine(migrated_postgres, pool_size=1, max_overflow=0, pool_timeout=0.2)
    factory = sessionmaker(engine, expire_on_commit=False)
    persist = SqlPersistSession(factory, engine)
    first, second = persist.payment_callback_lock(tenant, billing), persist.payment_callback_lock(tenant, billing)
    try:
        assert first.__enter__()
        assert engine.pool.checkedout() == 0
        with factory() as session:
            session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(tenant)})
            row = session.get(HypermeshPaymentCallbackClaim, (tenant, billing))
            from datetime import timedelta
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
            await_token = row.token
            session.commit()
        assert second.__enter__()
        first.__exit__(None, None, None)
        with factory() as session:
            session.execute(text("SELECT set_config('app.current_tenant_id', :tid, true)"), {"tid": str(tenant)})
            row = session.get(HypermeshPaymentCallbackClaim, (tenant, billing))
            assert row is not None and row.token != await_token
        second.__exit__(None, None, None)
    finally:
        engine.dispose()


@pytest.mark.parametrize("first_passed", [True, False])
async def test_private_result_terminal_claim_is_atomic_across_replicas(placement, migrated_postgres, first_passed):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    from hypermesh_service.persist import SqlPersistSession

    lab, scope, lease_id, device = placement
    _, maker, _, tenant, revision, _, _, _ = lab
    job_id = uuid.uuid4()
    async with maker() as session:
        session.add(HypermeshJob(id=job_id, tenant_id=tenant, device_id=device.id, kind="lease_start", status="pending", source_ref=f"hmblob:{revision}", created_at=datetime.now(UTC)))
        await session.commit()
    replicas = [SqlPersistSession.from_url(migrated_postgres) for _ in range(2)]
    barrier = threading.Barrier(2)
    def report(index):
        barrier.wait(timeout=5)
        passed = first_passed if index == 0 else not first_passed
        return replicas[index].compare_and_set_job_result(tenant, job_id, {"status": "passed" if passed else "failed", "image_hash": "sha256:" + ("a" if passed else "b") * 64, "completed_at": datetime.now(UTC)})
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(report, [0, 1]))
        assert sum(won for won, row in results) == 1
        assert results[0][1]["status"] == results[1][1]["status"]
        assert results[0][1]["image_hash"] == results[1][1]["image_hash"]
        won, stored = replicas[0].compare_and_set_job_result(tenant, job_id, {"status": "failed", "image_hash": "later"})
        assert not won and stored["image_hash"] != "later"
    finally:
        for replica in replicas:
            replica._engine.dispose()


@pytest.mark.parametrize("rejection", [401, 403])
async def test_private_activation_reauthenticates_after_authority(placement, monkeypatch, rejection):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobStatus, TunnelStatus
    from hypermesh_service.store import HypermeshStore

    lab, scope, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    await attach(placement)
    async with maker() as session:
        saved = await session.get(HypermeshLease, lease_id)
        model = Lease.model_validate({c.key: getattr(saved, c.key) for c in saved.__table__.columns})
    model = model.model_copy(update={"status": "starting"})
    # Use enum-validated lifecycle state as production hydration does.
    model = Lease.model_validate(model.model_dump() | {"private_model": model.private_model, "contract_id": uuid.uuid4(), "contract_until": datetime.now(UTC) + timedelta(hours=1)})
    store = HypermeshStore()
    store.leases_for(tenant)[lease_id] = model
    job = leases._enqueue_lease_start(store, model).model_copy(update={"status": JobStatus.PASSED, "image_hash": "sha256:" + "a" * 64})
    monkeypatch.setattr(store, "tunnel_for_lease", lambda *args: SimpleNamespace(ack_applied=True, status=TunnelStatus.ALLOCATED))
    monkeypatch.setattr(renter, "refresh_start_job", AsyncMock(return_value=job))
    events = []
    async def authorize(*args, **kwargs):
        events.append("authority")
    async def reauthenticate():
        events.append("device_auth")
        raise HTTPException(rejection, "Credential revoked or host banned")
    monkeypatch.setattr(renter, "authorize_lease", authorize)
    with pytest.raises(HTTPException) as error:
        await leases.maybe_activate_lease(store, tenant, lease_id, reauthenticate=reauthenticate)
    assert error.value.status_code == rejection
    assert events == ["authority", "device_auth"]
    assert store.leases_for(tenant)[lease_id].status.value == "starting"
    assert not store.tickets_for(tenant)


async def test_operator_start_sees_a_private_start_queued_on_another_replica(placement):
    from hypermesh_service.leases import _enqueue_lease_start, enqueue_lease_start_when_fresh
    from hypermesh_service.persist import _device_from_row
    from hypermesh_service.store import HypermeshStore

    lab, scope, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    await attach(placement)
    async with maker() as session:
        saved = await session.get(HypermeshLease, lease_id)
        model = Lease.model_validate({c.key: getattr(saved, c.key) for c in saved.__table__.columns})
        host = await session.get(HypermeshDevice, device.id)
        payload = {c.key: getattr(host, c.key) for c in host.__table__.columns}
    payload["path_a"] = {"intake_result": "accepted", "sku": "test", "vendor": "test", "module": "test", "identity": "test"}
    queued = _enqueue_lease_start(HypermeshStore(), model)
    async with maker() as session:
        session.add(HypermeshJob(**queued.model_dump()))
        await session.commit()
    other = HypermeshStore()
    other.devices_for(tenant)[device.id] = _device_from_row(payload)
    assert (await enqueue_lease_start_when_fresh(other, model)).id == queued.id
    async with maker() as session:
        rows = list(await session.scalars(select(HypermeshJob).where(
            HypermeshJob.lease_id == lease_id, HypermeshJob.kind == "lease_start", HypermeshJob.status == "pending")))
    assert [row.id for row in rows] == [queued.id]


async def test_retiring_an_invalid_start_keeps_a_result_accepted_elsewhere(placement, migrated_postgres, monkeypatch):
    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.interfaces.api import routes as api
    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.private_models import validation as lab_validation
    from hypermesh_service.store import HypermeshStore

    lab, scope, lease_id, device = placement
    _, maker, _, tenant, revision, _, _, _ = lab
    stale = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id, kind="lease_start", lease_id=lease_id,
        source_ref=f"hmblob:{revision}", created_at=datetime.now(UTC))
    async with maker() as session:
        session.add(HypermeshJob(**stale.model_dump() | {"status": "passed", "image_hash": "sha256:" + "a" * 64,
            "completed_at": datetime.now(UTC)}))
        await session.commit()
    persist = SqlPersistSession.from_url(migrated_postgres)
    store = HypermeshStore()
    store._persist = persist
    store.jobs.setdefault(tenant, {})[stale.id] = stale
    jobs = iter([stale, None])
    monkeypatch.setattr(lab_validation, "next_lab_job", AsyncMock(return_value=None))
    monkeypatch.setattr(api, "next_agent_job", lambda *args: next(jobs))
    monkeypatch.setattr(renter, "renter_workload", AsyncMock(side_effect=HTTPException(409, "closed")))
    try:
        response = await api._agent_pull_selected(SimpleNamespace(), store, SimpleNamespace(tenant_id=tenant, id=device.id))
        assert response.status_code == 204
        async with maker() as session:
            stored = await session.get(HypermeshJob, stale.id)
        assert stored.status == "passed" and stored.image_hash == "sha256:" + "a" * 64
    finally:
        persist._engine.dispose()


async def test_operations_only_rollout_loads_stops_but_not_private_starts(placement, monkeypatch):
    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.store import HypermeshStore

    lab, _, lease_id, device = placement
    _, maker, _, tenant, revision, _, _, _ = lab
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_ENABLED", "1")
    monkeypatch.delenv("HYPERMESH_MODEL_RENTER_ENABLED", raising=False)
    start = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id, lease_id=lease_id,
        kind="lease_start", source_ref=f"hmblob:{revision}", created_at=datetime.now(UTC))
    ordinary = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
        kind="lease_start", created_at=datetime.now(UTC))
    stop = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id,
        kind="lease_stop", created_at=datetime.now(UTC))
    async with maker() as session:
        session.add_all(HypermeshJob(**job.model_dump()) for job in [start, ordinary, stop])
        await session.commit()
    store = HypermeshStore()
    await renter.refresh_device_jobs(store, device)
    loaded = set(store.jobs_for(tenant))
    assert stop.id in loaded and ordinary.id in loaded and start.id not in loaded
    monkeypatch.setenv("HYPERMESH_MODEL_RENTER_ENABLED", "1")
    store = HypermeshStore()
    await renter.refresh_device_jobs(store, device)
    assert start.id in set(store.jobs_for(tenant))


async def test_concurrent_private_start_inserts_leave_one_pending_start(placement, migrated_postgres):
    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.persist import SqlPersistSession, dump_for_persist
    from hypermesh_service.store import HypermeshStore

    lab, _, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab

    def start():
        return CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device.id, lease_id=lease_id,
            kind="lease_start", created_at=datetime.now(UTC))

    stores = []
    for _ in range(2):
        persist = SqlPersistSession.from_url(migrated_postgres)
        store = HypermeshStore()
        store._persist = persist
        stores.append(store)
    try:
        results = await asyncio.gather(*(asyncio.to_thread(store.add_pending_start_once, start()) for store in stores))
    finally:
        for store in stores:
            store._persist._engine.dispose()
    async with maker() as session:
        rows = list(await session.scalars(select(HypermeshJob).where(
            HypermeshJob.tenant_id == tenant, HypermeshJob.lease_id == lease_id,
            HypermeshJob.kind == "lease_start", HypermeshJob.status == "pending")))
    assert len(rows) == 1
    assert {job.id for job in results} == {rows[0].id}


async def test_unavailable_private_host_does_not_call_admission(placement, monkeypatch):
    lab, _, lease_id, device = placement
    _, maker, _, tenant, _, _, _, _ = lab
    await attach(placement)
    async with maker() as session:
        lease = await session.get(HypermeshLease, lease_id)
        lease.status = "starting"
        host = await session.get(HypermeshDevice, device.id)
        host.sell_state = "paused"
        await session.commit()
    authority = AsyncMock()
    monkeypatch.setattr(renter, "approved_authority", authority)
    with pytest.raises(HTTPException) as error:
        await renter.authorize_lease(tenant, lease_id)
    assert error.value.status_code == 503
    authority.assert_not_called()


async def test_stale_ordinary_start_cannot_be_inserted_after_private_attachment(placement, migrated_postgres):
    from hypermesh_service.persist import SqlPersistSession, dump_for_persist
    from hypermesh_service.store import HypermeshStore
    from hypermesh_service.leases import _enqueue_lease_start
    lab, _, lease_id, _ = placement
    _, maker, _, tenant, _, _, _, _ = lab
    async with maker() as session:
        saved = await session.get(HypermeshLease, lease_id)
        ordinary = Lease.model_validate({c.key: getattr(saved, c.key) for c in saved.__table__.columns})
    stale_job = _enqueue_lease_start(HypermeshStore(), ordinary)
    await attach(placement)
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        with pytest.raises(HTTPException) as error:
            persist.insert_pending_start_once(tenant, lease_id, stale_job.id, dump_for_persist(stale_job))
        assert error.value.status_code == 409
        async with maker() as session:
            assert await session.get(HypermeshJob, stale_job.id) is None
    finally:
        persist._engine.dispose()


async def test_private_placement_lists_unloaded_hosts_and_refuses_stale_hosts(placement):
    from datetime import timedelta
    lab, scope, _, device = placement
    client, maker, headers, _, revision, _, _, _ = lab
    async with maker() as session:
        lease = await session.get(HypermeshLease, placement[2])
        lease.billing_record_id = uuid.uuid4()
        await session.commit()
    path = f"{BASE}/{revision}/placement-hosts?validation_id={scope['validation_id']}"
    response = await client.get(path, headers=headers)
    assert response.status_code == 200, response.text
    assert [row["device_id"] for row in response.json()] == [str(device.id)]
    async with maker() as session:
        host = await session.get(HypermeshDevice, device.id)
        assert host.loaded_instance_state == "none"
        host.last_heartbeat_at = datetime.now(UTC) - timedelta(minutes=3)
        await session.commit()
    response = await client.get(path, headers=headers)
    assert response.status_code == 200 and response.json() == []


@pytest.mark.parametrize('expire_during', ['refresh', 'authorize', 'reauthenticate'])
async def test_private_activation_expiry_after_async_work_never_publishes_started(placement, monkeypatch, expire_during):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobStatus, TunnelStatus
    from hypermesh_service.store import HypermeshStore
    lab, _, lease_id, _ = placement
    _, maker, _, tenant, _, _, _, _ = lab
    await attach(placement)
    async with maker() as session:
        saved = await session.get(HypermeshLease, lease_id)
        model = Lease.model_validate({c.key:getattr(saved,c.key) for c in saved.__table__.columns})
    model = Lease.model_validate(model.model_dump() | {'private_model':model.private_model,
        'status':'starting','contract_id':uuid.uuid4(),'contract_until':datetime.now(UTC)+timedelta(hours=1)})
    store = HypermeshStore()
    store.leases_for(tenant)[lease_id] = model
    job = leases._enqueue_lease_start(store, model).model_copy(update={'status':JobStatus.PASSED,'image_hash':'sha256:'+'a'*64})
    monkeypatch.setattr(store, 'tunnel_for_lease', lambda *args: SimpleNamespace(ack_applied=True,status=TunnelStatus.ALLOCATED))
    def expire(stage):
        if expire_during == stage:
            current = store.leases_for(tenant)[lease_id]
            store.leases_for(tenant)[lease_id] = current.model_copy(update={'contract_until':datetime.now(UTC)-timedelta(seconds=1)})
    async def refresh(*args, **kwargs):
        expire('refresh')
        return job
    async def authorize(*args, **kwargs): expire('authorize')
    async def reauthenticate(): expire('reauthenticate')
    monkeypatch.setattr(renter, 'refresh_start_job', refresh)
    monkeypatch.setattr(renter, 'authorize_lease', authorize)
    published = AsyncMock()
    monkeypatch.setattr(leases, '_publish_lease_boundary', published)
    result = await leases.maybe_activate_lease(store, tenant, lease_id, reauthenticate=reauthenticate)
    assert result.status.value == 'failed'
    assert result.activated_at is None
    assert not store.tickets_for(tenant)
    assert all(call.kwargs['event_type'] != leases.LEASE_STARTED_V1 for call in published.call_args_list)
