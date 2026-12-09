"""Terminal charge/audit corrections become visible in the owning replica cache."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from hypermesh_service import leases
from hypermesh_service.billing_repository import correct_settled_refund
from hypermesh_service.domain.models import LeaseStatus
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore
from sqlalchemy import create_engine
from test_lease_heartbeat_loss_postgres import _lease, _tenant


def test_terminal_correction_refreshes_customer_charge_and_audit(migrated_postgres):
    tenant = _tenant(migrated_postgres)
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    ended = datetime.now(UTC) - timedelta(hours=2)
    original = _lease(tenant, LeaseStatus.ENDED).model_copy(
        update={"host_org_id": uuid.uuid4(), "gross_cents": 2400, "ended_at": ended}
    )
    store.leases_for(tenant)[original.id] = original
    operation = uuid.uuid4()
    engine = create_engine(migrated_postgres)
    try:
        result = correct_settled_refund(
            engine,
            tenant,
            lease_id=original.id,
            billing_record_id=original.billing_record_id,
            host_org_id=original.host_org_id,
            operation_id=operation,
            expected_gross_cents=2400,
            expected_reserved_cents=2400,
        )
        store.reload_billing_state(tenant)
        current = store.leases_for(tenant)[original.id]
        assert current.status == LeaseStatus.REFUNDED
        assert current.gross_cents == 0
        assert current.ended_at == ended
        assert uuid.UUID(result["audit_id"]) in store.lease_audit_for(tenant)
        assert store.lease_audit_for(tenant)[
            uuid.UUID(result["audit_id"])
        ].reason.startswith("late_refund:")
    finally:
        engine.dispose()


def test_delayed_failure_cannot_overwrite_terminal_correction(migrated_postgres, monkeypatch):
    tenant = _tenant(migrated_postgres)
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    ended = datetime.now(UTC) - timedelta(hours=2)
    original = _lease(tenant, LeaseStatus.ACTIVE).model_copy(
        update={"host_org_id": uuid.uuid4(), "gross_cents": 2500, "failed_at": ended}
    )
    store.leases_for(tenant)[original.id] = original
    stale = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    stale.leases_for(tenant)[original.id]  # A second failure already saw the same claim.
    engine = create_engine(migrated_postgres)
    operation = uuid.uuid4()
    correction = {
        "lease_id": original.id, "billing_record_id": original.billing_record_id,
        "host_org_id": original.host_org_id, "operation_id": operation,
        "expected_gross_cents": 2400, "expected_reserved_cents": 2500,
    }

    async def delayed_payment(*args):
        # The winning failure finishes while the other is awaiting payment,
        # then its completed settlement is legitimately corrected.
        store.leases_for(tenant)[original.id] = original.model_copy(
            update={"status": LeaseStatus.FAILED, "ended_at": ended}
        )
        correct_settled_refund(engine, tenant, **correction)

    monkeypatch.setattr(leases, "uncharge_undelivered_remainder", delayed_payment)
    for name in ("revoke_tunnels_for_lease", "revoke_lease_ticket", "_enqueue_lease_stop"):
        monkeypatch.setattr(leases, name, lambda *args, **kwargs: None)
    try:
        with pytest.raises(HTTPException) as refused:
            asyncio.run(leases.fail_lease(stale, tenant, original.id, reason="host_offline"))
        assert refused.value.status_code == 409
        fresh = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
        current = fresh.leases_for(tenant)[original.id]
        assert current.status == LeaseStatus.REFUNDED
        assert current.gross_cents == 0
        assert current.ended_at == ended
        assert current.failed_at == ended
        assert len(fresh.lease_audit_for(tenant)) == 1
        assert correct_settled_refund(engine, tenant, **correction)["gross_cents"] == 0
    finally:
        engine.dispose()


@pytest.mark.parametrize("correction_during_payment", [False, True])
def test_stale_renter_close_cannot_overwrite_corrected_lease(
    migrated_postgres, monkeypatch, correction_during_payment
):
    tenant = _tenant(migrated_postgres)
    store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    ended = datetime.now(UTC) - timedelta(hours=2)
    original = _lease(tenant, LeaseStatus.REFUNDED).model_copy(
        update={"host_org_id": uuid.uuid4(), "gross_cents": 2400, "ended_at": ended}
    )
    store.leases_for(tenant)[original.id] = original
    stale = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    stale.leases_for(tenant)[original.id]  # Hydrate the losing replica before correction.
    engine = create_engine(migrated_postgres)

    def correct():
        correct_settled_refund(
            engine, tenant, lease_id=original.id,
            billing_record_id=original.billing_record_id,
            host_org_id=original.host_org_id, operation_id=uuid.uuid4(),
            expected_gross_cents=2400, expected_reserved_cents=2400,
        )

    try:
        if correction_during_payment:
            # The loser is still awaiting payment while the winner's completed
            # settlement receives a late correction. Resume the real close path.
            class DelayedPayment:
                async def uncharge_undelivered(self, **kwargs):
                    correct()

            for name in ("revoke_tunnels_for_lease", "revoke_lease_ticket", "_enqueue_lease_stop"):
                monkeypatch.setattr(leases, name, lambda *args, **kwargs: None)
            monkeypatch.setattr(leases, "delivered_gross_cents", lambda *args, **kwargs: 2400)
            with pytest.raises(HTTPException) as refused:
                asyncio.run(leases._settle_renter_close(
                    stale, tenant, original.model_copy(update={"ended_at": None}),
                    payment=DelayedPayment(), closed_at=ended,
                ))
        else:
            correct()
            with pytest.raises(HTTPException) as refused:
                stale.leases_for(tenant)[original.id] = original
        assert refused.value.status_code == 409
        fresh = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
        assert fresh.leases_for(tenant)[original.id].gross_cents == 0
        assert fresh.leases_for(tenant)[original.id].ended_at == ended
        assert len(fresh.lease_audit_for(tenant)) == 1
    finally:
        engine.dispose()
