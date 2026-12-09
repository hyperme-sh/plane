"""Scheduled PostgreSQL checks for atomic lease decisions and audit/outbox."""

from datetime import UTC, datetime
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session
from hypermesh_service.domain.models import Lease, LeaseStatus
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore
from hypermesh_service.lease_transactions import commit_decision

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("failure", [None, "audit", "outbox", "commit"])
def test_decision_audit_and_event_commit_together(
    migrated_postgres, failure, monkeypatch
):
    engine = create_engine(migrated_postgres)
    tenant, identifier = uuid.uuid4(), uuid.uuid4()
    with engine.begin() as db:
        db.execute(
            text("INSERT INTO tenants (id,name,is_active) VALUES (:id,:name,true)"),
            {"id": tenant, "name": f"decision-{tenant}"},
        )
    store = HypermeshStore()
    store._persist = SqlPersistSession(lambda: Session(engine))
    lease = Lease(
        id=identifier,
        tenant_id=tenant,
        renter_user_id=uuid.uuid4(),
        kind="p1_hardware",
        status="suspended",
        class_id="agx-large",
        reserved_hours=1,
        created_at=datetime.now(UTC),
        gross_cents=100,
        refund_pending={"key": "frozen-refund", "amount_cents": 100},
    )
    store.leases_for(tenant)[identifier] = lease

    class Interrupted(Session):
        def add(self, row, **kwargs):
            super().add(row, **kwargs)
            if failure == "audit":
                raise RuntimeError("audit write interrupted")

        def commit(self):
            if failure == "commit":
                raise RuntimeError("commit interrupted")
            super().commit()

    store._persist = SqlPersistSession(lambda: Interrupted(engine))
    if failure == "outbox":
        from hypermesh_service import lease_transactions as transactions

        original = transactions.enqueue_projection_event

        def interrupted(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("outbox write interrupted")

        monkeypatch.setattr(transactions, "enqueue_projection_event", interrupted)

    def decide():
        return commit_decision(
            store,
            lease,
            expected={"status": LeaseStatus.SUSPENDED},
            updates={
                "status": LeaseStatus.REFUNDED,
                "gross_cents": 0,
                "ended_at": datetime.now(UTC),
                "refund_pending": lease.refund_pending | {"state": "acknowledged"},
            },
            operation="refund-ack:frozen-refund",
            reason="host_unavailable",
            emit=True,
        )

    try:
        if failure:
            with pytest.raises(RuntimeError):
                decide()
        else:
            assert decide().status is LeaseStatus.REFUNDED
            assert decide() is None
        with engine.connect() as db:
            db.execute(
                text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                {"tenant": str(tenant)},
            )
            assert db.execute(
                text("SELECT status,gross_cents FROM hypermesh_leases WHERE id=:id"),
                {"id": identifier},
            ).one() == (("suspended", 100) if failure else ("refunded", 0))
            expected = 0 if failure else 1
            assert (
                db.scalar(
                    text(
                        "SELECT count(*) FROM hypermesh_lease_audit WHERE lease_id=:id"
                    ),
                    {"id": identifier},
                )
                == expected
            )
            assert (
                db.scalar(
                    text("SELECT count(*) FROM service_outbox WHERE tenant_id=:tenant"),
                    {"tenant": tenant},
                )
                == expected
            )
    finally:
        engine.dispose()


@pytest.mark.asyncio
async def test_sql_callback_cannot_mark_pending_owner_payment_paid(migrated_postgres):
    from controlplane_events.payloads.payment_events import PaymentSucceededPayload
    from hypermesh_service.leases import apply_payment_succeeded
    from hypermesh_service.payment_client import FakePaymentClient

    engine = create_engine(migrated_postgres)
    tenant, identifier, billing = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with engine.begin() as db:
        db.execute(
            text("INSERT INTO tenants (id,name,is_active) VALUES (:id,:name,true)"),
            {"id": tenant, "name": f"pending-owner-{tenant}"},
        )
    store = HypermeshStore()
    store._persist = SqlPersistSession(lambda: Session(engine), engine)
    lease = Lease(
        id=identifier,
        tenant_id=tenant,
        renter_user_id=uuid.uuid4(),
        kind="p1_hardware",
        status="offered",
        class_id="agx-large",
        reserved_hours=1,
        created_at=datetime.now(UTC),
        gross_cents=100,
        billing_record_id=billing,
    )
    store.leases_for(tenant)[identifier] = lease
    payment = FakePaymentClient()
    payment.owner_records[(str(tenant), str(identifier))] = {
        "tenant_id": str(tenant),
        "lease_id": str(identifier),
        "billing_record_id": str(billing),
        "status": "pending",
        "amount_cents": 100,
        "currency": "usd",
    }
    try:
        answer = await apply_payment_succeeded(
            store,
            PaymentSucceededPayload(
                tenant_id=tenant, billing_record_id=billing, amount_cents=9999
            ),
            payment,
        )
        assert answer.status is LeaseStatus.OFFERED
        assert store.lease_by_id(tenant, identifier).status is LeaseStatus.OFFERED
        with engine.connect() as db:
            db.execute(
                text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                {"tenant": str(tenant)},
            )
            assert (
                db.scalar(
                    text(
                        "SELECT count(*) FROM hypermesh_lease_audit WHERE lease_id=:id"
                    ),
                    {"id": identifier},
                )
                == 0
            )
    finally:
        engine.dispose()


@pytest.mark.parametrize('legacy_json_null', [False, True])
def test_paid_binding_accepts_absent_accounting_quantity(migrated_postgres, legacy_json_null):
    engine = create_engine(migrated_postgres)
    tenant, identifier, billing = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    with engine.begin() as db:
        db.execute(text('INSERT INTO tenants (id,name,is_active) VALUES (:id,:name,true)'),
                   {'id':tenant, 'name':f'paid-binding-{tenant}'})
    store = HypermeshStore()
    store._persist = SqlPersistSession(lambda: Session(engine))
    lease = Lease(id=identifier, tenant_id=tenant, renter_user_id=uuid.uuid4(),
                  kind='p1_hardware', status='offered', class_id='agx-large',
                  reserved_hours=1, created_at=datetime.now(UTC))
    store.leases_for(tenant)[identifier] = lease
    if legacy_json_null:
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {'tenant':str(tenant)})
            db.execute(text("UPDATE hypermesh_leases SET accounting_quantity='null'::jsonb WHERE id=:id"), {'id':identifier})
    updated = commit_decision(store, lease, expected={'status':LeaseStatus.OFFERED},
                              updates={'billing_record_id':billing, 'payment_currency':'usd', 'gross_cents':400},
                              operation='intent-confirmed')
    assert updated.billing_record_id == billing
    with engine.begin() as db:
        db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"), {'tenant':str(tenant)})
        assert db.execute(text('SELECT accounting_quantity IS NULL FROM hypermesh_leases WHERE id=:id'),
                          {'id':identifier}).scalar_one() is True
