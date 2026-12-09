"""Large inventories keep bounded cleanup work and conservative health totals."""

import asyncio
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

from hypermesh_service.private_models import operations_worker as worker


async def test_cleanup_pass_is_bounded_concurrent_and_rotates_inventory():
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    seen, active, peak = [], 0, 0
    health = []
    async def blobs(**kwargs):
        for i in range(1000):
            yield SimpleNamespace(name=f"uploads/{tenant}/{revision}/0000", size=1,
                version_id=str(i), deleted=False, creation_time=datetime.now(UTC), etag=str(i))
    async def post(route, **kwargs):
        nonlocal active, peak
        if route == "cleanup-claim":
            seen.append(kwargs["json"]["version_id"])
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0)
            active -= 1
        if route == "storage-health":
            health.append(kwargs["json"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"allowed": False})
    async def get(*args, **kwargs):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"deletion_revisions": [], "declared_files": {f"uploads/{tenant}/{revision}/0000": 1}})
    async def messages(**kwargs):
        for item in []:
            yield item
    service = SimpleNamespace(account_name="privateaccount",
        get_container_client=lambda name: SimpleNamespace(list_blobs=blobs))
    api = SimpleNamespace(post=post, get=get)
    queue = SimpleNamespace(peek_messages=messages)
    first = await worker.maintain(api, service, queue, {tenant})
    assert len(seen) == 256 and peak == 8
    assert health[0]["physical_bytes"] == 1000 and health[0]["version_count"] == 1000
    assert first["next_cursor"] == 256
    await worker.maintain(api, service, queue, {tenant}, cursor=first["next_cursor"])
    assert len(seen) == 512 and len(set(seen)) == 512


def test_eviction_dispatch_waits_for_operations_rollout(monkeypatch):
    from hypermesh_service.domain.models import CertJob
    from hypermesh_service.lab_pull_disk import next_agent_job
    from hypermesh_service.store import HypermeshStore
    tenant, device = uuid.uuid4(), uuid.uuid4()
    store = HypermeshStore()
    job = CertJob(id=uuid.uuid4(), tenant_id=tenant, device_id=device,
        kind="model_evict", created_at=datetime.now(UTC))
    store.jobs_for(tenant)[job.id] = job
    host = SimpleNamespace(id=device, tenant_id=tenant)
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_ENABLED", "0")
    assert next_agent_job(store, host) is None
    assert store.jobs_for(tenant)[job.id].status == "pending"
    monkeypatch.setenv("HYPERMESH_MODEL_OPERATIONS_ENABLED", "1")
    assert next_agent_job(store, host).id == job.id


def test_eviction_cannot_be_serialized_as_a_certification_v1_event():
    import pytest
    from hypermesh_service.domain.models import CertJob
    job = CertJob(id=uuid.uuid4(), tenant_id=uuid.uuid4(), device_id=uuid.uuid4(),
        kind="model_evict", created_at=datetime.now(UTC))
    with pytest.raises(ValueError):
        job.to_event_payload()


async def test_reconciliation_checks_authority_with_bounded_concurrency(monkeypatch):
    from hypermesh_service.private_models import operations, renter
    active, peak = 0, 0
    async def check(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
    monkeypatch.setattr(renter, "approved_authority", check)
    results = await operations.reconciliation_authorities(uuid.uuid4(), [SimpleNamespace() for _ in range(100)])
    assert all(results) and len(results) == 100
    assert peak == 32


async def test_reconciliation_cancels_remaining_checks_after_server_failure(monkeypatch):
    import pytest
    from fastapi import HTTPException
    from hypermesh_service.private_models import operations, renter
    started, finished, cancelled = 0, 0, 0
    async def check(*args):
        nonlocal started, finished, cancelled
        started += 1
        if started == 1:
            raise HTTPException(503, "authority unavailable")
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled += 1
            raise
        finished += 1
    monkeypatch.setattr(renter, "approved_authority", check)
    with pytest.raises(HTTPException) as error:
        await operations.reconciliation_authorities(uuid.uuid4(), [SimpleNamespace() for _ in range(100)])
    assert error.value.status_code == 503
    at_failure = started
    assert at_failure < 100 and cancelled == at_failure - 1 and finished == 0
    await asyncio.sleep(0)
    assert started == at_failure


def _inventory_service(blobs, containers):
    def container(name):
        containers.append(name)
        return SimpleNamespace(list_blobs=blobs)
    return SimpleNamespace(account_name="privateaccount", get_container_client=container)


async def _noop_api(posts, declared=None):
    async def post(route, **kwargs):
        posts.append((route, kwargs))
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"allowed": False})
    async def get(*args, **kwargs):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"deletion_revisions": [], "declared_files": declared or {}})
    return SimpleNamespace(post=post, get=get)


async def test_inventory_counts_deleted_versions_and_skips_version_only_markers():
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    name = f"uploads/{tenant}/{revision}/0000"
    seen_include = []
    async def blobs(**kwargs):
        seen_include.append(kwargs["include"])
        yield SimpleNamespace(name=name, size=None, version_id=None, deleted=True,
            has_versions_only=True, creation_time=None, etag=None)
        yield SimpleNamespace(name=name, size=7, version_id="v1", deleted=True,
            has_versions_only=None, creation_time=datetime.now(UTC), etag="e")
    async def messages(**kwargs):
        for item in []:
            yield item
    containers, posts = [], []
    api = await _noop_api(posts, {name: 7})
    report = await worker.maintain(api, _inventory_service(blobs, containers), SimpleNamespace(peek_messages=messages), {tenant})
    assert "deletedwithversions" in seen_include[0]
    assert report["physical_bytes"] == 7 and report["versions"] == 1


async def test_inventory_uses_the_configured_quarantine_container(monkeypatch):
    import pytest
    monkeypatch.setenv("HYPERMESH_MODEL_QUARANTINE_CONTAINER", "model-quarantine-2")
    assert worker.quarantine_container() == "model-quarantine-2"
    monkeypatch.setenv("HYPERMESH_MODEL_QUARANTINE_CONTAINER", "Bad_Name")
    with pytest.raises(ValueError):
        worker.quarantine_container()
    tenant = uuid.uuid4()
    async def blobs(**kwargs):
        for item in []:
            yield item
    async def messages(**kwargs):
        for item in []:
            yield item
    containers, posts = [], []
    api = await _noop_api(posts)
    await worker.maintain(api, _inventory_service(blobs, containers), SimpleNamespace(peek_messages=messages), {tenant}, container_name="model-quarantine-2")
    assert containers == ["model-quarantine-2"]


async def test_tenant_reconciliation_is_concurrent_and_bounded_by_one_deadline(monkeypatch):
    import pytest
    tenants = {uuid.uuid4() for _ in range(64)}
    active, peak = 0, 0
    async def post(route, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return SimpleNamespace(raise_for_status=lambda: None)
    await worker.reconcile_tenants(SimpleNamespace(post=post), tenants)
    assert peak == worker.RECONCILE_CONCURRENCY
    monkeypatch.setattr(worker, "RECONCILE_DEADLINE_SECONDS", 0.05)
    started = 0
    async def stuck(route, **kwargs):
        nonlocal started
        started += 1
        await asyncio.sleep(60)
    with pytest.raises(TimeoutError):
        await worker.reconcile_tenants(SimpleNamespace(post=stuck), tenants)
    assert started == worker.RECONCILE_CONCURRENCY


async def test_mutex_marker_is_released_while_only_recoverable_data_remains():
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    data = f"uploads/{tenant}/{revision}/0000"
    async def blobs(**kwargs):
        yield SimpleNamespace(name="locks/" + data, size=0, version_id="m1", deleted=False,
            has_versions_only=None, creation_time=datetime.now(UTC), etag="m")
        yield SimpleNamespace(name=data, size=7, version_id="v1", deleted=True,
            has_versions_only=None, creation_time=datetime.now(UTC), etag="e")
    async def messages(**kwargs):
        for item in []:
            yield item
    posts = []
    api = await _noop_api(posts)
    async def get(*args, **kwargs):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"deletion_revisions": [], "declared_files": {data: 7}})
    api.get = get
    await worker.maintain(api, _inventory_service(blobs, []), SimpleNamespace(peek_messages=messages), {tenant})
    claims = [kwargs["json"] for route, kwargs in posts if route == "cleanup-claim"]
    assert [claim["lock_marker"] for claim in claims] == [True]


async def test_retention_plans_are_fetched_concurrently_under_one_deadline(monkeypatch):
    import pytest
    tenants = {uuid.uuid4() for _ in range(64)}
    active, peak = 0, 0
    async def get(route, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"declared_files": {}, "deletion_revisions": []})
    plans = await worker.retention_plans(SimpleNamespace(get=get), tenants)
    assert set(plans) == tenants and peak == worker.RECONCILE_CONCURRENCY
    monkeypatch.setattr(worker, "RECONCILE_DEADLINE_SECONDS", 0.05)
    async def stuck(route, **kwargs):
        await asyncio.sleep(60)
    with pytest.raises(TimeoutError):
        await worker.retention_plans(SimpleNamespace(get=stuck), tenants)


async def test_tenant_phases_run_concurrently_and_health_is_stamped_when_sent():
    tenants = {uuid.uuid4() for _ in range(64)}
    active = {"plan": 0, "health": 0}
    peak = {"plan": 0, "health": 0}
    stamps = []
    completed = []

    async def blobs(**kwargs):
        for item in []:
            yield item

    async def get(route, **kwargs):
        active["plan"] += 1
        peak["plan"] = max(peak["plan"], active["plan"])
        await asyncio.sleep(0)
        active["plan"] -= 1
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"deletion_revisions": ["r"], "declared_files": {}})

    async def post(route, **kwargs):
        if route == "storage-health":
            active["health"] += 1
            peak["health"] = max(peak["health"], active["health"])
            await asyncio.sleep(0.001)
            active["health"] -= 1
            stamps.append(kwargs["json"]["observed_at"])
        if route.endswith("cleanup-complete"):
            completed.append(kwargs["params"]["tenant_id"])
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"allowed": False})

    async def messages(**kwargs):
        for item in []:
            yield item

    service = SimpleNamespace(account_name="privateaccount",
        get_container_client=lambda name: SimpleNamespace(list_blobs=blobs))
    await worker.maintain(SimpleNamespace(post=post, get=get), service,
        SimpleNamespace(peek_messages=messages), tenants)
    assert peak["plan"] == worker.RECONCILE_CONCURRENCY and peak["health"] == worker.RECONCILE_CONCURRENCY
    assert len(completed) == 64 and len(stamps) == 64
    assert len(set(stamps)) > 1


async def test_preflight_phases_share_one_deadline(monkeypatch):
    import pytest
    monkeypatch.setattr(worker, "PREFLIGHT_DEADLINE_SECONDS", 0.2)
    tenant = uuid.uuid4()
    async def slow_get(route, **kwargs):
        await asyncio.sleep(0.15)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"declared_files": {}, "deletion_revisions": []})
    reconcile_calls = []
    async def slow_post(route, **kwargs):
        reconcile_calls.append(route)
        await asyncio.sleep(0.15)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})
    async def blobs(**kwargs):
        for item in []:
            yield item
    async def messages(**kwargs):
        for item in []:
            yield item
    service = SimpleNamespace(account_name="privateaccount",
        get_container_client=lambda name: SimpleNamespace(list_blobs=blobs))
    # Each phase alone fits the budget; together they do not.
    with pytest.raises(TimeoutError):
        await worker.maintain(SimpleNamespace(post=slow_post, get=slow_get), service,
            SimpleNamespace(peek_messages=messages), {tenant})
    assert reconcile_calls == ["reconcile"]


def test_full_lifecycle_history_never_blocks_revocation_or_delete_request():
    import pytest
    from fastapi import HTTPException

    from hypermesh_service.private_models.operations import audit

    row = SimpleNamespace(lifecycle_audit=[
        {"actor": "o", "action": "hold", "reason": "r", "at": "t"} for _ in range(256)
    ])
    with pytest.raises(HTTPException):
        audit(row, "owner", "hold", "again")
    audit(row, "owner", "revoke", "closing")
    audit(row, "owner", "delete_requested", "closing")
    assert len(row.lifecycle_audit) <= 256
    assert [entry["action"] for entry in row.lifecycle_audit[-2:]] == ["revoke", "delete_requested"]


async def test_whole_pass_work_shares_one_absolute_deadline(monkeypatch):
    import pytest

    monkeypatch.setattr(worker, "PASS_WORK_DEADLINE_SECONDS", 0.2)
    tenant = uuid.uuid4()
    posts = []

    async def slow_get(route, **kwargs):
        await asyncio.sleep(0.15)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"deletion_revisions": [], "declared_files": {}})

    async def slow_post(route, **kwargs):
        posts.append(route)
        await asyncio.sleep(0.15)
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {})

    async def blobs(**kwargs):
        for item in []:
            yield item

    async def messages(**kwargs):
        for item in []:
            yield item

    service = SimpleNamespace(account_name="privateaccount",
        get_container_client=lambda name: SimpleNamespace(list_blobs=blobs))
    # Reconciliation and retention each fit alone; together they exceed the pass.
    with pytest.raises(TimeoutError):
        await worker.maintain(SimpleNamespace(post=slow_post, get=slow_get), service,
            SimpleNamespace(peek_messages=messages), {tenant})
    assert "storage-health" not in posts


def _fenced_inventory(declared_after_snapshot):
    tenant, revision = uuid.uuid4(), uuid.uuid4()
    name = f"uploads/{tenant}/{revision}/0000"
    reads = []

    async def blobs(**kwargs):
        # A revision created after the first plan snapshot already has its mutex marker.
        yield SimpleNamespace(name="locks/" + name, size=0, version_id="v1", deleted=False,
            creation_time=datetime.now(UTC), etag="e")

    async def get(route, **kwargs):
        reads.append(route)
        declared = {name: 1} if declared_after_snapshot and len(reads) > 1 else {}
        return SimpleNamespace(raise_for_status=lambda: None,
            json=lambda: {"declared_files": declared, "deletion_revisions": []})

    async def post(route, **kwargs):
        return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"allowed": False})

    async def messages(**kwargs):
        for item in []:
            yield item

    service = SimpleNamespace(account_name="privateaccount",
        get_container_client=lambda name: SimpleNamespace(list_blobs=blobs))
    return tenant, service, SimpleNamespace(post=post, get=get), SimpleNamespace(peek_messages=messages), reads


async def test_upload_created_after_the_plan_snapshot_is_resolved_not_fatal():
    tenant, service, api, queue, reads = _fenced_inventory(True)
    await worker.maintain(api, service, queue, {tenant})
    # The plan was read again once the listing showed a path it did not declare.
    assert reads.count("retention-plan") == 2


async def test_path_the_authority_still_does_not_declare_fails_closed():
    import pytest
    tenant, service, api, queue, _reads = _fenced_inventory(False)
    with pytest.raises(ValueError, match="model_inventory_undeclared"):
        await worker.maintain(api, service, queue, {tenant})
