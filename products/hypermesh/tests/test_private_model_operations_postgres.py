"""Lifecycle closure is durable before any stop, eviction or blob deletion."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from hypermesh_service.models import (
    HypermeshJob,
    HypermeshLease,
    HypermeshModelRevision,
    HypermeshModelStorageHealth,
)
from hypermesh_service.private_models import operations, renter
from sqlalchemy import select
from test_private_model_upload_postgres import BASE, account, created
from test_private_model_upload_postgres import plane as plane  # noqa: PLC0414
from test_private_renter_postgres import attach
from test_private_renter_postgres import placement as placement  # noqa: PLC0414
from test_private_validation_postgres import lab as lab  # noqa: PLC0414

pytestmark = pytest.mark.integration
INTERNAL = "/api/v1/hypermesh/internal/private-models"
TOKEN = {"X-Model-Operations-Token": "o" * 32}


@pytest.fixture
async def lifecycle(placement, monkeypatch):
    client = placement[0][0]
    client._transport.app.include_router(operations.router, prefix="/api/v1")
    client._transport.app.include_router(operations.internal, prefix="/api/v1")
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_TOKEN", "o" * 32)
    return placement


async def test_revocation_closes_dispatch_and_queues_durable_stop_evict_once(lifecycle):
    lab, _, lease_id, device = lifecycle
    client, maker, headers, tenant, revision, _, _, _ = lab
    await attach(lifecycle)
    async with maker() as session:
        lease = await session.get(HypermeshLease, lease_id)
        lease.status = "active"
        job = HypermeshJob(
            id=uuid.uuid4(),
            tenant_id=tenant,
            device_id=device.id,
            kind="lease_start",
            lease_id=lease_id,
            status="pending",
            created_at=datetime.now(UTC),
            source_ref=f"hmblob:{revision}",
        )
        session.add(job)
        await session.commit()
    response = await client.post(
        f"{BASE}/{revision}/revoke", headers=headers, json={"reason": "Owner revoked"}
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "revoked"
    assert (
        await client.post(
            f"{BASE}/{revision}/revoke", headers=headers, json={"reason": "retry"}
        )
    ).json() == response.json()
    async with maker() as session:
        jobs = list(
            await session.scalars(
                select(HypermeshJob).where(HypermeshJob.tenant_id == tenant)
            )
        )
        assert sum(job.kind == "lease_stop" for job in jobs) == 1
        # Stop results use the private pending-to-terminal claim.
        assert next(job for job in jobs if job.kind == "lease_stop").source_ref == f"hmblob:{revision}"
        assert sum(job.kind == "model_evict" for job in jobs) == 2
        assert next(job for job in jobs if job.kind == "lease_start").status == "failed"
        row = await session.get(HypermeshModelRevision, revision)
        assert len(row.lifecycle_audit) == 1
        assert row.retain_until > datetime.now(UTC) + timedelta(days=29)
    with pytest.raises(Exception, match="Completed private runtime validation"):
        await renter.authorize_lease(tenant, lease_id)


async def test_delete_preserves_retention_holds_and_live_references(lifecycle):
    lab, _, _lease_id, _ = lifecycle
    client, maker, headers, tenant, revision, _, _, _ = lab
    await attach(lifecycle)
    response = await client.post(
        f"{BASE}/{revision}/delete",
        headers=headers,
        json={"reason": "Delete private revision"},
    )
    assert response.status_code == 200 and response.json()["state"] == "deleting"
    plan = await client.get(
        INTERNAL + "/retention-plan", headers=TOKEN, params={"tenant_id": str(tenant)}
    )
    assert plan.status_code == 200 and plan.json()["protected_versions"]
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.retain_until = datetime.now(UTC) - timedelta(seconds=1)
        for job in await session.scalars(
            select(HypermeshJob).where(HypermeshJob.kind == "model_evict")
        ):
            job.status = "passed"
        await session.commit()
    assert (
        await client.post(
            f"{INTERNAL}/{revision}/retention",
            headers=TOKEN,
            params={"tenant_id": str(tenant)},
            json={"hold": True, "reason": "Legal preservation"},
        )
    ).status_code == 200
    plan = await client.get(
        INTERNAL + "/retention-plan", headers=TOKEN, params={"tenant_id": str(tenant)}
    )
    assert plan.json()["protected_prefixes"] and not plan.json()["deletion_revisions"]
    await client.post(
        f"{INTERNAL}/{revision}/retention",
        headers=TOKEN,
        params={"tenant_id": str(tenant)},
        json={"hold": False, "reason": "Preservation released"},
    )
    plan = await client.get(
        INTERNAL + "/retention-plan", headers=TOKEN, params={"tenant_id": str(tenant)}
    )
    assert plan.json()["deletion_revisions"] == [str(revision)]


@pytest.mark.parametrize(
    "failure",
    ["missing", "stale", "unhealthy", "budget", "versions", "headroom", "janitor", "queue"],
)
async def test_physical_health_failures_issue_no_write_grants(plane, failure):
    client, maker, storage = plane
    headers, tenant, _, _ = await account(maker)
    revision = await created(client, headers)
    async with maker() as session:
        health = await session.get(HypermeshModelStorageHealth, (tenant, "modeltest"))
        if failure == "missing":
            await session.delete(health)
        elif failure == "stale":
            health.observed_at -= timedelta(minutes=6)
        elif failure == "unhealthy":
            health.healthy = False
        elif failure == "budget":
            health.physical_bytes = 999_999_999_999
        elif failure == "versions":
            health.version_count = 10_000
        elif failure == "headroom":
            # One version below the budget leaves no room for a file's data
            # and mutex versions.
            health.version_count = 10_000 - 1
        elif failure == "janitor":
            health.janitor_at -= timedelta(hours=2)
        else:
            health.queue_age_seconds = 301
        await session.commit()
    response = await client.post(f"{BASE}/{revision}/upload-grants", headers=headers)
    assert response.status_code in (409, 503)
    assert storage.grants == []


async def test_lifecycle_actions_keep_owner_and_worker_authority_separate(lifecycle):
    lab, _, _, _ = lifecycle
    client, maker, headers, tenant, revision, _, _, _ = lab
    stranger, _, _, _ = await account(maker, tenant)
    assert (
        await client.post(
            f"{BASE}/{revision}/delete", headers=stranger, json={"reason": "Delete"}
        )
    ).status_code == 404
    assert (
        await client.get(
            INTERNAL + "/retention-plan",
            headers=headers,
            params={"tenant_id": str(tenant)},
        )
    ).status_code == 401


async def test_cleanup_claim_preserves_live_version_and_blocks_concurrent_hold(
    lifecycle,
):
    lab, _, _, _ = lifecycle
    client, maker, _headers, tenant, revision, _, _, _ = lab
    body = {
        "tenant_id": str(tenant),
        "revision_id": str(revision),
        "index": 0,
        "version_id": "v1",
        "created_at": (datetime.now(UTC) - timedelta(days=3)).isoformat(),
    }
    response = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
    assert response.status_code == 200 and response.json()["allowed"] is False
    # An obsolete version can be removed without touching the sealed version.
    body["version_id"] = "orphan-v0"
    response = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
    assert response.json()["allowed"] is True
    hold = await client.post(
        f"{INTERNAL}/{revision}/retention",
        headers=TOKEN,
        params={"tenant_id": str(tenant)},
        json={"hold": True, "reason": "Preserve"},
    )
    assert hold.status_code == 409
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.cleanup_claim_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    hold = await client.post(
        f"{INTERNAL}/{revision}/retention",
        headers=TOKEN,
        params={"tenant_id": str(tenant)},
        json={"hold": True, "reason": "Preserve"},
    )
    assert hold.status_code == 200
    assert (
        await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
    ).json()["allowed"] is False


@pytest.mark.parametrize("state", ["aborted", "uploading"])
async def test_empty_aborted_or_expired_upload_releases_quota_after_inventory(plane, monkeypatch, state):
    from types import SimpleNamespace

    import httpx
    from hypermesh_service.private_models import database, operations_worker
    from test_private_model_upload_postgres import payload

    client, maker, _storage = plane
    monkeypatch.setenv("HYPERMESH_MODEL_MAX_BYTES", "10")
    monkeypatch.setenv("HYPERMESH_MODEL_OWNER_QUOTA_BYTES", "10")
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_TOKEN", "o" * 32)
    monkeypatch.setattr(database, "get_session_maker", lambda: maker)
    client._transport.app.include_router(operations.internal, prefix="/api/v1")
    headers, tenant, _, _ = await account(maker)
    revision = uuid.UUID(await created(client, headers))
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.state = state
        row.created_at = datetime.now(UTC) - timedelta(hours=26)
        row.expires_at = datetime.now(UTC) - timedelta(hours=2)
        row.retention_hold = True
        await session.commit()
    assert (await client.post(BASE, headers=headers, json=payload())).status_code == 409
    plan = await client.get(INTERNAL + "/retention-plan", headers=TOKEN, params={"tenant_id": str(tenant)})
    assert str(revision) not in plan.json()["deletion_revisions"]
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.retention_hold = False
        await session.commit()
    async def empty(**kwargs):
        for item in []:
            yield item
    service = SimpleNamespace(account_name="modeltest", get_container_client=lambda name:
                              SimpleNamespace(list_blobs=empty))
    async with httpx.AsyncClient(transport=client._transport,
        base_url="https://plane.test" + INTERNAL + "/", headers=TOKEN) as api:
        await operations_worker.maintain(api, service, SimpleNamespace(peek_messages=empty), {tenant})
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        assert row.state == "deleted" and row.lifecycle_audit[-1]["action"] == "deleted"
    assert (await client.post(BASE, headers=headers, json=payload())).status_code == 200


async def test_cleanup_completion_is_target_scoped_and_terminal_retry_is_idempotent(lifecycle):
    from sqlalchemy import event

    lab, _, _, _ = lifecycle
    client, maker, headers, tenant, revision, _, _, _ = lab
    await client.post(f"{BASE}/{revision}/delete", headers=headers, json={"reason": "Delete"})
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.retain_until = datetime.now(UTC) - timedelta(seconds=1)
        for job in await session.scalars(select(HypermeshJob).where(HypermeshJob.kind == "model_evict")):
            job.status = "passed"
        row.retention_hold = True
        await session.commit()
    path = f"{INTERNAL}/{revision}/cleanup-complete"
    assert (await client.post(path, headers=TOKEN, params={"tenant_id": str(tenant)})).status_code == 409
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.retention_hold = False
        await session.commit()
    from hypermesh_service.models import HypermeshModelAccountBudget
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        entries = len(row.manifest) * 2
        budget = await session.get(HypermeshModelAccountBudget, row.storage_account)
        before = budget.reserved_entries
        assert before >= entries
    queries = []
    engine = maker.kw["bind"].sync_engine
    def record(_connection, _cursor, statement, _parameters, _context, _many):
        if statement.lstrip().startswith("SELECT") and "hypermesh_" in statement:
            queries.append(statement)
    event.listen(engine, "before_cursor_execute", record)
    try:
        completed = await client.post(path, headers=TOKEN, params={"tenant_id": str(tenant)})
    finally:
        event.remove(engine, "before_cursor_execute", record)
    assert completed.status_code == 200 and completed.json()["state"] == "deleted"
    assert len(queries) == 3  # One locked revision, live references, outstanding evictions.
    assert "hypermesh_model_revisions.id =" in queries[0]
    retry = await client.post(path, headers=TOKEN, params={"tenant_id": str(tenant)})
    assert retry.status_code == 200 and retry.json() == completed.json()
    # Completion releases the shared account entries once, never on retry.
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        budget = await session.get(HypermeshModelAccountBudget, row.storage_account)
        assert budget.reserved_entries == before - entries
    plan = await client.get(INTERNAL + "/retention-plan", headers=TOKEN, params={"tenant_id": str(tenant)})
    assert str(revision) not in plan.json()["deletion_revisions"]


@pytest.mark.parametrize("state", ["revoked", "deleting", "deleted"])
async def test_abort_cannot_reopen_closed_unsealed_revision(plane, state):
    client, maker, _ = plane
    headers, _tenant, _, _ = await account(maker)
    revision = uuid.UUID(await created(client, headers))
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.state = state
        row.retain_until = datetime.now(UTC) + timedelta(days=30)
        await session.commit()
    aborted = await client.post(f"{BASE}/{revision}/abort", headers=headers)
    assert aborted.status_code == 409
    async with maker() as session:
        assert (await session.get(HypermeshModelRevision, revision)).state == state


async def test_discarded_upload_respects_explicit_retention_deadline(plane, monkeypatch):
    from hypermesh_service.private_models import database

    client, maker, _ = plane
    monkeypatch.setattr(database, "get_session_maker", lambda: maker)
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_TOKEN", "o" * 32)
    client._transport.app.include_router(operations.internal, prefix="/api/v1")
    headers, tenant, _, _ = await account(maker)
    revision = uuid.UUID(await created(client, headers))
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.state = "aborted"
        row.created_at = datetime.now(UTC) - timedelta(hours=26)
        row.expires_at = datetime.now(UTC) - timedelta(hours=2)
        row.retain_until = datetime.now(UTC) + timedelta(days=30)
        await session.commit()
    params = {"tenant_id": str(tenant)}
    plan = await client.get(INTERNAL + "/retention-plan", headers=TOKEN, params=params)
    assert str(revision) not in plan.json()["deletion_revisions"]
    assert plan.json()["protected_prefixes"] == [f"uploads/{tenant}/{revision}/"]
    claim = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json={
        "tenant_id": str(tenant), "revision_id": str(revision), "index": 0,
        "version_id": "old-version", "created_at": (datetime.now(UTC) - timedelta(hours=26)).isoformat(),
    })
    assert claim.json()["allowed"] is False
    complete = await client.post(f"{INTERNAL}/{revision}/cleanup-complete", headers=TOKEN, params=params)
    assert complete.status_code == 409
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.retain_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    plan = await client.get(INTERNAL + "/retention-plan", headers=TOKEN, params=params)
    assert str(revision) in plan.json()["deletion_revisions"]


async def test_revocation_fences_a_racing_lease_activation(lifecycle, migrated_postgres):
    from hypermesh_service.persist import SqlPersistSession

    lab, _, lease_id, _device = lifecycle
    client, maker, headers, tenant, revision, _, _, _ = lab
    await attach(lifecycle)
    async with maker() as session:
        lease = await session.get(HypermeshLease, lease_id)
        lease.status = "starting"
        await session.commit()
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        response = await client.post(
            f"{BASE}/{revision}/revoke", headers=headers, json={"reason": "Owner revoked"}
        )
        assert response.status_code == 200, response.text
        async with maker() as session:
            lease = await session.get(HypermeshLease, lease_id)
            assert lease.status == "starting"
        # Activation that read the lease before closure cannot win afterwards.
        assert not persist.compare_and_set_lease(
            tenant, lease_id, expect_status="starting", status="active", private_open=True
        )
        async with maker() as session:
            assert (await session.get(HypermeshLease, lease_id)).status == "starting"
    finally:
        persist._engine.dispose()


async def test_storage_health_tolerates_small_worker_clock_skew(lifecycle):
    lab, _, _, _ = lifecycle
    client, maker, _, tenant, _, _, _, _ = lab

    def report(offset):
        stamp = (datetime.now(UTC) + offset).isoformat()
        return {
            "tenant_id": str(tenant), "account": "modeltest", "observed_at": stamp,
            "janitor_at": stamp, "physical_bytes": 1, "version_count": 1,
            "queue_age_seconds": 0, "healthy": True,
        }

    ahead = await client.post(INTERNAL + "/storage-health", headers=TOKEN, json=report(timedelta(seconds=30)))
    assert ahead.status_code == 200 and ahead.json() == {"accepted": True}
    async with maker() as session:
        row = await session.get(HypermeshModelStorageHealth, (tenant, "modeltest"))
        assert row.observed_at <= datetime.now(UTC) and row.janitor_at <= datetime.now(UTC)
    far = await client.post(INTERNAL + "/storage-health", headers=TOKEN, json=report(timedelta(minutes=10)))
    assert far.status_code == 409


@pytest.mark.parametrize("value", ["not-a-number", "0", "9999"])
async def test_revocation_survives_invalid_retention_configuration(lifecycle, monkeypatch, value):
    lab, _, _, _ = lifecycle
    client, maker, headers, _tenant, revision, _, _, _ = lab
    await attach(lifecycle)
    monkeypatch.setenv("HYPERMESH_MODEL_RETENTION_DAYS", value)
    response = await client.post(
        f"{BASE}/{revision}/revoke", headers=headers, json={"reason": "Owner revoked"}
    )
    assert response.status_code == 200, response.text
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        assert row.revoked_at is not None
        # Data is kept for the longest valid period rather than refusing to close.
        assert row.retain_until - row.revoked_at >= timedelta(days=364)


async def test_gateway_ticket_reload_reads_tickets_and_revocations_in_one_snapshot(lifecycle, migrated_postgres):
    from sqlalchemy import text

    from hypermesh_service.persist import SqlPersistSession
    from hypermesh_service.store import HypermeshStore

    lab, _, lease, device = lifecycle
    tenant = lab[3]
    persist = SqlPersistSession.from_url(migrated_postgres)
    try:
        original = persist._read_table
        calls = []

        def racing(session, table, tenant_id, strict):
            result = original(session, table, tenant_id, strict)
            calls.append(table)
            if len(calls) == 1:
                # After the first table is read, a start result writes its ticket
                # and the closure commits its revocation on other connections.
                with persist._session_factory() as other:
                    other.execute(text("SELECT set_config('app.current_tenant_id', :t, true)"), {"t": str(tenant)})
                    other.execute(text(
                        "INSERT INTO hypermesh_tickets (lease_id, tenant_id, device_id, assigned_gateway_id,"
                        " client_address, status, exp, ticket, purpose) VALUES (:l, :t, :d, :g, '10.0.0.2/32',"
                        " 'active', now() + interval '1 hour', 'x', 'renter')"),
                        {"l": lease, "t": tenant, "d": device.id, "g": uuid.uuid4()})
                    other.execute(text("INSERT INTO hypermesh_revoked_tickets (lease_id, tenant_id) VALUES (:l, :t)"),
                        {"l": lease, "t": tenant})
                    other.commit()
            return result

        persist._read_table = racing
        store = HypermeshStore()
        store._persist = persist
        store.reload_gateway_tickets(tenant)
        # A mixed read would hold the ticket without its revocation.
        assert lease not in store.tickets.get(tenant, {})
        assert lease not in store.revoked_tickets.get(tenant, set())
        persist._read_table = original
        store.reload_gateway_tickets(tenant)
        assert lease not in store.tickets.get(tenant, {})
        assert lease in store.revoked_tickets[tenant]
    finally:
        persist._engine.dispose()


async def test_operator_offboarding_makes_every_revision_cleanup_eligible_now(lifecycle):
    lab, _, _, _ = lifecycle
    client, maker, _headers, tenant, revision, _, _, _ = lab
    await attach(lifecycle)
    url = INTERNAL + "/offboard-tenant"
    params = {"tenant_id": str(tenant)}
    # Owner credentials are not the operator credential.
    assert (await client.post(url, params=params, json={"reason": "Tenant removal"})).status_code == 401
    response = await client.post(url, headers=TOKEN, params=params, json={"reason": "Tenant removal"})
    assert response.status_code == 200, response.text
    assert response.json() == {"tenant_id": str(tenant), "closed": 1, "held": 0}
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        assert row.state == "deleting" and row.revoked_at is not None and row.delete_requested_at is not None
        assert [entry["actor"] for entry in row.lifecycle_audit if entry["action"] == "delete_requested"] == ["operations"]
        for job in await session.scalars(select(HypermeshJob).where(HypermeshJob.kind == "model_evict")):
            job.status = "passed"
        await session.commit()
    plan = await client.get(INTERNAL + "/retention-plan", headers=TOKEN, params=params)
    # No wait for the retention period: the janitor may remove the bytes now.
    assert plan.json()["deletion_revisions"] == [str(revision)]
    # Running it again changes nothing.
    again = await client.post(url, headers=TOKEN, params=params, json={"reason": "Tenant removal"})
    assert again.json()["closed"] == 1


async def test_operator_offboarding_keeps_a_revision_under_retention_hold(lifecycle):
    lab, _, _, _ = lifecycle
    client, maker, _headers, tenant, revision, _, _, _ = lab
    await attach(lifecycle)
    params = {"tenant_id": str(tenant)}
    assert (await client.post(f"{INTERNAL}/{revision}/retention", headers=TOKEN, params=params,
        json={"hold": True, "reason": "Legal preservation"})).status_code == 200
    response = await client.post(INTERNAL + "/offboard-tenant", headers=TOKEN, params=params,
        json={"reason": "Tenant removal"})
    assert response.json()["held"] == 1
    async with maker() as session:
        for job in await session.scalars(select(HypermeshJob).where(HypermeshJob.kind == "model_evict")):
            job.status = "passed"
        await session.commit()
    plan = await client.get(INTERNAL + "/retention-plan", headers=TOKEN, params=params)
    assert not plan.json()["deletion_revisions"]
async def test_unsealed_committed_blob_requires_retention_and_deletion_eligibility(lifecycle):
    lab, _, _, _ = lifecycle
    client, maker, _, tenant, revision, _, _, _ = lab
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.sealed_files = []
        row.state = "revoked"
        row.retain_until = datetime.now(UTC) + timedelta(days=30)
        await session.commit()
    body = {"tenant_id": str(tenant), "revision_id": str(revision), "index": 0,
            "version_id": "unsealed-committed", "created_at": (datetime.now(UTC) - timedelta(days=3)).isoformat()}
    response = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
    assert response.status_code == 200 and not response.json()["allowed"]
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.retain_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
    # Expired retention alone does not authorize deleting owner data.
    response = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
    assert not response.json()["allowed"]


async def test_reconcile_checks_every_live_scope_beyond_one_thousand(lifecycle, monkeypatch):
    from hypermesh_service.models import HypermeshModelValidation
    from hypermesh_service.private_models import renter
    lab, scope, lease_id, _ = lifecycle
    client, maker, _, tenant, _, _, _, _ = lab
    await attach(lifecycle)
    async with maker() as session:
        validation = await session.get(HypermeshModelValidation, uuid.UUID(scope["validation_id"]))
        template = {c.key: getattr(validation, c.key) for c in validation.__table__.columns}
        lease = await session.get(HypermeshLease, lease_id)
        lease.status = "active"
        lease_template = {c.key: getattr(lease, c.key) for c in lease.__table__.columns}
        for _ in range(1000):
            identifier = uuid.uuid4()
            session.add(HypermeshModelValidation(**(template | {"id": identifier, "request_id": uuid.uuid4(), "lab_job_id": uuid.uuid4()})))
            session.add(HypermeshLease(**(lease_template | {"id": uuid.uuid4(), "private_model": lease.private_model | {"validation_id": str(identifier)}})))
        await session.commit()
    seen = set()
    async def authorities(tenant_id, rows):
        assert tenant_id == tenant and len(rows) <= 128
        seen.update(row.id for row in rows)
        return [True] * len(rows)
    async def local_approved(*args, **kwargs):
        return None
    monkeypatch.setattr(operations, "reconciliation_authorities", authorities)
    monkeypatch.setattr(renter, "approved", local_approved)
    response = await client.post(INTERNAL + "/reconcile", headers=TOKEN, params={"tenant_id": str(tenant)})
    assert response.status_code == 200, response.text
    assert len(seen) == 1001


@pytest.mark.parametrize("upload_state", ["uploading", "aborted"])
async def test_staged_cleanup_refuses_live_grants_then_accepts_expired_upload(lifecycle, upload_state):
    lab, _, _, _ = lifecycle
    client, maker, _, tenant, revision, _, _, _ = lab
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.state = upload_state
        row.sealed_files = []
        row.sealed_at = None
        row.created_at = datetime.now(UTC) - timedelta(days=3)
        row.expires_at = datetime.now(UTC) + timedelta(hours=1)
        await session.commit()
    body = {"tenant_id": str(tenant), "revision_id": str(revision), "index": 0,
            "version_id": None, "created_at": (datetime.now(UTC) - timedelta(days=3)).isoformat()}
    response = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
    assert response.status_code == 200 and not response.json()["allowed"]
    async with maker() as session:
        row = await session.get(HypermeshModelRevision, revision)
        row.expires_at = datetime.now(UTC) - timedelta(days=2)
        await session.commit()
    response = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
    assert response.status_code == 200 and response.json()["allowed"], response.text
    marker = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body | {"lock_marker": True})
    assert not marker.json()["allowed"]
    for changes in [{"retention_hold": True}, {"retain_until": datetime.now(UTC) + timedelta(days=1)}]:
        async with maker() as session:
            row = await session.get(HypermeshModelRevision, revision)
            row.retention_hold = False
            for field, value in changes.items():
                setattr(row, field, value)
            await session.commit()
        denied = await client.post(INTERNAL + "/cleanup-claim", headers=TOKEN, json=body)
        assert not denied.json()["allowed"]
