"""Real lease-owner failure/retry, concurrency, and durable replay behavior."""
import asyncio
import uuid
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi import HTTPException
from hypermesh_service.leases import apply_lease_violation
from hypermesh_service.domain.models import LeaseStatus, JobKind
from hypermesh_service.payment_client import FakePaymentClient
from hypermesh_service.persist import MemoryPersistSession, SqlPersistSession
from hypermesh_service.store import HypermeshStore
from test_lease_heartbeat_loss_postgres import _lease, _tenant

@pytest.mark.parametrize('backend', ['memory', 'postgres'])
def test_refund_retries_and_replays_after_restart(backend, request):
    if backend == 'postgres':
        url = request.getfixturevalue('migrated_postgres')
        tenant = _tenant(url)
        persist = SqlPersistSession.from_url(url)
    else:
        tenant = uuid.uuid4(); persist = MemoryPersistSession()
    store = HypermeshStore(persist)
    lease = _lease(tenant, LeaseStatus.ACTIVE)
    store.leases_for(tenant)[lease.id] = lease
    operation = uuid.uuid4()
    payment = FakePaymentClient()
    class Flaky:
        async def uncharge_undelivered(self, **kwargs):
            raise RuntimeError('bounded upstream outage')
    async def call(store, payment, action='refund'):
        return await apply_lease_violation(store, tenant, lease.id, action=action,
            payment=payment, operation_id=operation)
    with pytest.raises(RuntimeError): asyncio.run(call(store, Flaky()))
    assert store.leases_for(tenant)[lease.id].status == LeaseStatus.ACTIVE
    assert asyncio.run(call(store, payment)).status == LeaseStatus.REFUNDED
    if backend == 'postgres':
        restarted = HypermeshStore(SqlPersistSession.from_url(url))
    else:
        restarted = HypermeshStore(MemoryPersistSession(persist.snapshot()))
    for _ in range(3):
        assert asyncio.run(call(restarted, payment)).status == LeaseStatus.REFUNDED
    assert len(payment.uncharges) == 1
    assert len([j for j in restarted.jobs_for(tenant).values() if j.kind == JobKind.LEASE_STOP]) == 1
    assert len(restarted.lease_audit_for(tenant)) == 1
    with pytest.raises(HTTPException) as conflict:
        asyncio.run(call(restarted, payment, 'stop'))
    assert conflict.value.status_code == 409


def test_concurrent_sql_workers_and_lost_ack(migrated_postgres):
    import threading
    tenant = _tenant(migrated_postgres)
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    lease = _lease(tenant, LeaseStatus.ACTIVE)
    store.leases_for(tenant)[lease.id] = lease
    operation = uuid.uuid4()
    entered = threading.Event(); release = threading.Event()
    payment = FakePaymentClient()
    class Paused:
        async def uncharge_undelivered(self, **kwargs):
            entered.set()
            assert await asyncio.to_thread(release.wait, 10)
            await payment.uncharge_undelivered(**kwargs)
    def call(client, pay):
        return asyncio.run(apply_lease_violation(client, tenant, lease.id,
            action='refund', operation_id=operation, payment=pay))
    # Hydrate both replicas before the deliberately paused operation. In the
    # full suite, unrelated historical rows can make construction exceed the
    # bounded pause; that must not release ownership before this assertion.
    replica = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(call, store, Paused())
        try:
            assert entered.wait(10)
            with pytest.raises(HTTPException) as busy:
                call(replica, payment)
            assert busy.value.status_code == 503
        finally:
            release.set()
        assert first.result(timeout=15).status == LeaseStatus.REFUNDED
    # The consumer never saw the first ack. A new process reuses its operation.
    fresh = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert call(fresh, payment).status == LeaseStatus.REFUNDED
    assert len(payment.uncharges) == 1
    assert len(fresh.lease_audit_for(tenant)) == 1


@pytest.mark.parametrize('receipt_completed', [True, False])
def test_long_lived_replicas_refresh_after_enforcement_lock(migrated_postgres, receipt_completed):
    from sqlalchemy import create_engine, text
    tenant = _tenant(migrated_postgres)
    cold = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert not cold.leases_for(tenant)
    writer = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    lease = _lease(tenant, LeaseStatus.ACTIVE)
    writer.leases_for(tenant)[lease.id] = lease
    stale = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert stale.leases_for(tenant)[lease.id].status == LeaseStatus.ACTIVE
    operation = uuid.uuid4(); payment = FakePaymentClient()
    def call(store):
        return asyncio.run(apply_lease_violation(store, tenant, lease.id,
            action='refund', operation_id=operation, payment=payment))
    assert call(writer).status == LeaseStatus.REFUNDED
    if not receipt_completed:
        # Simulate exit after the lease transition, before receipt completion.
        engine = create_engine(migrated_postgres)
        with engine.begin() as c:
            c.execute(text('UPDATE hypermesh_violation_operations SET completed_at=NULL WHERE tenant_id=:tid AND operation_id=:op'), {'tid':tenant, 'op':operation})
        engine.dispose()
    assert stale.leases_for(tenant)[lease.id].status == LeaseStatus.ACTIVE
    assert call(stale).status == LeaseStatus.REFUNDED
    assert call(cold).status == LeaseStatus.REFUNDED
    assert len(payment.uncharges) == 1
    fresh = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert len(fresh.lease_audit_for(tenant)) == 1
    assert len([j for j in fresh.jobs_for(tenant).values() if j.kind == JobKind.LEASE_STOP]) == 1


@pytest.mark.parametrize("action", ["stop", "refund"])
@pytest.mark.parametrize("close_status", [LeaseStatus.SUSPENDED, LeaseStatus.REFUNDED])
def test_pending_renter_close_is_not_completed_enforcement(action, close_status):
    from datetime import UTC, datetime
    tenant = uuid.uuid4(); store = HypermeshStore(MemoryPersistSession())
    lease = _lease(tenant, close_status).model_copy(update={'close_requested_at':datetime.now(UTC)})
    store.leases_for(tenant)[lease.id] = lease
    operation = uuid.uuid4(); payment = FakePaymentClient()
    def call():
        return asyncio.run(apply_lease_violation(store, tenant, lease.id,
            action=action, operation_id=operation, payment=payment))
    with pytest.raises(HTTPException) as pending:
        call()
    assert pending.value.status_code == 503
    receipt = store._persist.rows['violation_operations'][str(tenant)][str(operation)]
    assert not receipt['completed']
    assert payment.uncharges == []
    # The owning renter-close workflow subsequently completes settlement.
    store.leases_for(tenant)[lease.id] = lease.model_copy(update={'status':LeaseStatus.REFUNDED, 'ended_at':datetime.now(UTC)})
    assert call().status == LeaseStatus.REFUNDED
    assert receipt['completed']
    assert payment.uncharges == []


def test_losing_failure_claim_keeps_receipt_pending_until_terminal(monkeypatch):
    from datetime import UTC, datetime
    tenant = uuid.uuid4(); store = HypermeshStore(MemoryPersistSession())
    lease = _lease(tenant, LeaseStatus.ACTIVE)
    store.leases_for(tenant)[lease.id] = lease
    payment = FakePaymentClient(); operation = uuid.uuid4()
    original = store.claim_lease_transition
    def competing_owner(*args, **kwargs):
        store.leases_for(tenant)[lease.id] = lease.model_copy(update={'failed_at':datetime.now(UTC)})
        return False
    monkeypatch.setattr(store, 'claim_lease_transition', competing_owner)
    def call():
        return asyncio.run(apply_lease_violation(store, tenant, lease.id,
            action='stop', payment=payment, operation_id=operation))
    with pytest.raises(HTTPException) as pending:
        call()
    assert pending.value.status_code == 503
    assert not store._persist.rows['violation_operations'][str(tenant)][str(operation)]['completed']
    assert not payment.uncharges
    monkeypatch.setattr(store, 'claim_lease_transition', original)
    assert call().status == LeaseStatus.FAILED
    assert len(payment.uncharges) == 1
    assert call().status == LeaseStatus.FAILED
    assert len(payment.uncharges) == 1
