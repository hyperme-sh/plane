"""Live-lease reads and the failure claim on PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, text

from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore

pytestmark = pytest.mark.integration
_DATABASES = {}


def _tenant(url: str) -> uuid.UUID:
    tenant_id = uuid.uuid4()
    engine = create_engine(url)
    try:
        with engine.begin() as connection:
            connection.execute(
                text("INSERT INTO tenants (id, name, is_active) VALUES (:id, :name, true)"),
                {"id": tenant_id, "name": f"lease-offline-{tenant_id}"},
            )
    finally:
        engine.dispose()
    _DATABASES[tenant_id] = url
    return tenant_id


def _lease(tenant_id: uuid.UUID, status: LeaseStatus) -> Lease:
    now = datetime.now(UTC)
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind=LeaseKind.P1_HARDWARE,
        status=status,
        renter_user_id=uuid.uuid4(),
        host_org_id=uuid.uuid4(),
        class_id="agx-large",
        device_id=uuid.uuid4(),
        reserved_hours=1,
        created_at=now - timedelta(hours=1),
        activated_at=now - timedelta(minutes=30) if status is LeaseStatus.ACTIVE else None,
        billing_record_id=uuid.uuid4(),
        gross_cents=1000,
    )
    from native_lease_identity import seed_identity
    if tenant_id in _DATABASES:
        seed_identity(_DATABASES[tenant_id], lease)
    return lease


def test_live_lease_read_filters_in_sql_and_one_claim_wins(migrated_postgres: str) -> None:
    tenant_id = _tenant(migrated_postgres)
    persist = SqlPersistSession.from_url(migrated_postgres)
    writer = HypermeshStore(persist)
    rows = {status: _lease(tenant_id, status) for status in LeaseStatus}
    for lease in rows.values():
        writer.leases_for(tenant_id)[lease.id] = lease

    reader = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert tenant_id in reader.known_tenant_ids()
    assert reader.try_tenant_job_lock(tenant_id, "probe")
    assert not writer.try_tenant_job_lock(tenant_id, "probe")
    reader.release_tenant_job_lock(tenant_id, "probe")
    assert writer.try_tenant_job_lock(tenant_id, "probe")
    writer.release_tenant_job_lock(tenant_id, "probe")
    live = reader.leases_with_status(
        tenant_id, frozenset({LeaseStatus.STARTING, LeaseStatus.ACTIVE})
    )
    assert {lease.id for lease in live} == {
        rows[LeaseStatus.STARTING].id,
        rows[LeaseStatus.ACTIVE].id,
    }

    active = rows[LeaseStatus.ACTIVE]
    stamp = datetime.now(UTC) - timedelta(minutes=10)
    first = writer.claim_lease_transition(
        tenant_id, active.id, expect_status=LeaseStatus.ACTIVE, failed_at=stamp
    )
    second = reader.claim_lease_transition(
        tenant_id, active.id, expect_status=LeaseStatus.ACTIVE, failed_at=stamp
    )
    ended = reader.claim_lease_transition(
        tenant_id, active.id, expect_status=LeaseStatus.ACTIVE, status=LeaseStatus.ENDED
    )
    assert (first, second, ended) == (True, False, False)
    assert reader.leases_for(tenant_id)[active.id].failed_at == stamp
    assert reader.leases_for(tenant_id)[active.id].status is LeaseStatus.ACTIVE


def test_live_lease_partial_index_exists(migrated_postgres: str) -> None:
    engine = create_engine(migrated_postgres)
    try:
        with engine.connect() as connection:
            indexdef = connection.execute(
                text(
                    "SELECT indexdef FROM pg_indexes "
                    "WHERE tablename = 'hypermesh_leases' "
                    "AND indexname = 'ix_hm_leases_tenant_live'"
                )
            ).scalar_one()
    finally:
        engine.dispose()
    assert "(tenant_id, status)" in indexdef
    assert "starting" in indexdef and "active" in indexdef


def test_renter_close_claim_stores_its_time_for_other_replicas(migrated_postgres: str) -> None:
    tenant_id = _tenant(migrated_postgres)
    writer = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    lease = _lease(tenant_id, LeaseStatus.ACTIVE)
    writer.leases_for(tenant_id)[lease.id] = lease

    closed_at = datetime.now(UTC).replace(microsecond=0)
    assert writer.claim_lease_transition(
        tenant_id,
        lease.id,
        expect_status=LeaseStatus.ACTIVE,
        status=LeaseStatus.REFUNDED,
        close_requested_at=closed_at,
    )
    sibling = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    held = sibling.leases_for(tenant_id)[lease.id]
    assert held.status is LeaseStatus.REFUNDED
    assert held.ended_at is None
    assert held.close_requested_at == closed_at
    later = closed_at + timedelta(seconds=5)
    first = writer.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.REFUNDED, ended_at=later, gross_cents=600
    )
    second = sibling.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.REFUNDED, ended_at=later, gross_cents=600
    )
    assert (first, second) == (True, False)
    assert sibling.leases_for(tenant_id)[lease.id].ended_at == later
    assert sibling.leases_for(tenant_id)[lease.id].gross_cents == 600


def test_receipt_versions_survive_postgres_restart(migrated_postgres):
    tenant_id = _tenant(migrated_postgres)
    writer = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    lease = _lease(tenant_id, LeaseStatus.PAID).model_copy(update={
        'ruleset_version': 'lease-fixed-hour/v1',
        'throughput_map_version': 'catalog-throughput/v1:' + 'a' * 64})
    writer.leases_for(tenant_id)[lease.id] = lease
    reader = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    stored = reader.leases_for(tenant_id)[lease.id]
    assert stored.ruleset_version == lease.ruleset_version
    assert stored.throughput_map_version == lease.throughput_map_version
    assert 'throughput_map_version' not in stored.model_dump(mode='json')


def test_receipt_loads_exact_tenant_and_lease_in_postgres(migrated_postgres, monkeypatch):
    from sqlalchemy import event
    tenant_id = _tenant(migrated_postgres)
    persist = SqlPersistSession.from_url(migrated_postgres)
    writer = HypermeshStore(persist)
    lease = _lease(tenant_id, LeaseStatus.PAID).model_copy(update={'ruleset_version': 'original'})
    writer.leases_for(tenant_id)[lease.id] = lease
    reader = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    def no_history(*args, **kwargs):
        raise AssertionError('Receipt must not scan lease history')
    monkeypatch.setattr(reader._persist, 'load_rows', no_history)
    statements = []
    def query(_conn, _cursor, statement, _params, _context, _many):
        if 'FROM hypermesh_leases' in statement:
            statements.append(statement)
    event.listen(reader._persist._engine, 'before_cursor_execute', query)
    try:
        for _ in range(3):
            assert reader.lease_by_id(tenant_id, lease.id).ruleset_version == 'original'
        assert reader.lease_by_id(uuid.uuid4(), lease.id) is None
        assert reader.lease_by_id(tenant_id, uuid.uuid4()) is None
    finally:
        event.remove(reader._persist._engine, 'before_cursor_execute', query)
    assert len(statements) == 5
    assert all('hypermesh_leases.id =' in statement and 'hypermesh_leases.tenant_id =' in statement for statement in statements)


@pytest.mark.parametrize("published", [False, True])
def test_historical_ended_window_claim_preserves_original_time_and_is_tenant_scoped(migrated_postgres, published):
    tenant_id = _tenant(migrated_postgres)
    writer = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    ended_at = datetime.now(UTC).replace(microsecond=0)
    lease = _lease(tenant_id, LeaseStatus.ENDED).model_copy(update={
        "activated_at": ended_at - timedelta(seconds=82), "ended_at": ended_at,
        "contract_until": ended_at - timedelta(seconds=18), "contract_id": uuid.uuid4(),
        "gross_cents": 400,
    })
    writer.leases_for(tenant_id)[lease.id] = lease
    if not published:
        # Historical rows predate the owner outbox. Model that snapshot without
        # weakening the production rejection of changed published facts.
        engine = create_engine(migrated_postgres)
        try:
            with engine.begin() as connection:
                connection.execute(text("DELETE FROM service_outbox WHERE tenant_id=:tenant"), {"tenant": tenant_id})
        finally:
            engine.dispose()
    stale = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    stale.leases_for(tenant_id)
    assert not writer.claim_lease_transition(
        uuid.uuid4(), lease.id, expect_status=LeaseStatus.ENDED,
        close_requested_at=ended_at, reconcile_ended=True,
    )
    assert not writer.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.ENDED,
        close_requested_at=ended_at + timedelta(seconds=1), reconcile_ended=True,
    )
    assert writer.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.ENDED,
        close_requested_at=ended_at, reconcile_ended=True,
    )
    assert not stale.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.ENDED,
        close_requested_at=ended_at, reconcile_ended=True,
    )
    held = stale.leases_for(tenant_id)[lease.id]
    assert held.status is LeaseStatus.SUSPENDED
    assert held.ended_at is None and held.close_requested_at == ended_at
    assert held.activated_at == lease.activated_at and held.contract_until == lease.contract_until
    assert held.gross_cents == 400
    from hypermesh_service.billing_repository import load_lease_delivery
    engine = create_engine(migrated_postgres)
    try:
        assert load_lease_delivery(engine, tenant_id, billing_record_id=lease.billing_record_id).lease_status == "suspended"
    finally:
        engine.dispose()
    if published:
        with pytest.raises(ValueError, match="identity reused with different facts"):
            stale.claim_lease_transition(
                tenant_id, lease.id, expect_status=LeaseStatus.SUSPENDED,
                status=LeaseStatus.ENDED, ended_at=ended_at, gross_cents=6,
            )
        unchanged = HypermeshStore(SqlPersistSession.from_url(migrated_postgres)).leases_for(tenant_id)[lease.id]
        assert unchanged.status is LeaseStatus.SUSPENDED
        assert unchanged.gross_cents == 400
        return
    assert stale.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.SUSPENDED, status=LeaseStatus.ENDED, ended_at=ended_at, gross_cents=6,
    )
    assert not writer.claim_lease_transition(
        tenant_id, lease.id, expect_status=LeaseStatus.ENDED,
        close_requested_at=ended_at, reconcile_ended=True,
    )
    done = writer.leases_for(tenant_id)[lease.id]
    assert done.gross_cents == 6 and done.ended_at == ended_at

    from hypermesh_service.billing_repository import load_lease_delivery
    engine = create_engine(migrated_postgres)
    try:
        assert load_lease_delivery(engine, tenant_id, billing_record_id=lease.billing_record_id).lease_status == "ended"
    finally:
        engine.dispose()


@pytest.mark.parametrize("failure_offset,deadline", [(20, True), (-5, True), (None, True), (20, False)])
def test_financial_failure_evidence_is_capped_without_rewriting_detection(
    migrated_postgres, failure_offset, deadline
):
    from hypermesh_service.billing_repository import load_lease_delivery

    tenant_id = _tenant(migrated_postgres)
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    until = datetime.now(UTC).replace(microsecond=0)
    failed = until + timedelta(minutes=failure_offset) if failure_offset is not None else None
    lease = _lease(tenant_id, LeaseStatus.ACTIVE).model_copy(update={
        "contract_id": uuid.uuid4() if deadline else None,
        "contract_until": until if deadline else None,
        "failed_at": failed,
    })
    store.leases_for(tenant_id)[lease.id] = lease
    engine = create_engine(migrated_postgres)
    try:
        evidence = load_lease_delivery(engine, tenant_id, billing_record_id=lease.billing_record_id)
    finally:
        engine.dispose()
    expected = min(failed, until) if failed is not None and deadline else failed
    assert evidence.failed_at == expected
    assert HypermeshStore(SqlPersistSession.from_url(migrated_postgres)).leases_for(tenant_id)[lease.id].failed_at == failed
