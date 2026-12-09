"""A frozen financial close releases capacity without completing its refund."""

import uuid
from datetime import UTC, datetime

import pytest
from hypermesh_service import leases
from hypermesh_service.billing_repository import claim_payment_host, load_lease_delivery
from hypermesh_service.domain.models import JobStatus, LeaseStatus
from hypermesh_service.models import HypermeshDevice, HypermeshTicket, HypermeshTunnel
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from test_lease_heartbeat_loss_postgres import _lease, _tenant

pytestmark = pytest.mark.integration


@pytest.mark.parametrize(
    "status,closing,available",
    [
        (LeaseStatus.SUSPENDED, True, True),
        (LeaseStatus.SUSPENDED, False, False),
        (LeaseStatus.PAID, True, False),
        (LeaseStatus.STARTING, True, False),
        (LeaseStatus.ACTIVE, True, False),
        (LeaseStatus.ENDED, False, True),
    ],
)
@pytest.mark.parametrize("decision", [False, True])
def test_host_claim_ignores_only_closing_suspensions(
    migrated_postgres, status, closing, available, decision
):
    from hypermesh_service.billing_repository import claim_payment_host as billing_claim
    from hypermesh_service.lease_transactions import commit_decision
    def claim_payment_host(engine, tenant, billing, identifier, *, release=False):
        if not decision or release:
            return billing_claim(engine, tenant, billing, identifier, release=release)
        current = store.lease_by_id(tenant, identifier)
        return commit_decision(store, current, expected={"status":LeaseStatus.OFFERED},
            updates={"status":LeaseStatus.PAID}, operation="closing-host-test", host_free=True) is not None
    tenant = _tenant(migrated_postgres)
    engine = create_engine(migrated_postgres)
    try:
        store = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
        original = _lease(tenant, status).model_copy(
            update={"close_requested_at": datetime.now(UTC) if closing else None}
        )
        with Session(engine) as session:
            session.merge(
                HypermeshDevice(
                    id=original.device_id,
                    tenant_id=tenant,
                    class_id="agx-large",
                    host_org_id=uuid.uuid4(),
                    serial=str(uuid.uuid4()),
                    usdc_pubkey="native-test-host-wallet",
                    path_a={
                        "sku": "AGX Orin 64GB",
                        "vendor": "NVIDIA",
                        "module": "AGX Orin 64GB",
                        "identity": str(original.device_id),
                    },
                    path_b_state="green",
                    loaded_instance_state="green",
                    created_at=datetime.now(UTC),
                )
            )
            session.commit()
        store.leases_for(tenant)[original.id] = original
        offer = _lease(tenant, LeaseStatus.OFFERED).model_copy(
            update={"device_id": original.device_id}
        )
        store.leases_for(tenant)[offer.id] = offer
        if status is LeaseStatus.SUSPENDED and closing:
            # A committed financial claim is not a durable stop. Partial
            # preparation/revocation must keep the host occupied.
            assert not claim_payment_host(
                engine, tenant, offer.billing_record_id, offer.id
            )
            leases.revoke_lease_ticket(store, tenant, original.id)
            assert not claim_payment_host(
                engine, tenant, offer.billing_record_id, offer.id
            )
            pending = leases._enqueue_lease_stop(store, original)
            assert not claim_payment_host(
                engine, tenant, offer.billing_record_id, offer.id
            )
            store.jobs_for(tenant)[pending.id] = pending.model_copy(
                update={"status": JobStatus.FAILED}
            )
            assert not claim_payment_host(
                engine, tenant, offer.billing_record_id, offer.id
            )
            replacement = leases._enqueue_lease_stop(store, original)
            assert replacement.id != pending.id
            assert not claim_payment_host(
                engine, tenant, offer.billing_record_id, offer.id
            )
            store.jobs_for(tenant)[replacement.id] = replacement.model_copy(
                update={"status": JobStatus.PASSED}
            )
            # Readiness is checked in SQL, even when revocation or detachment
            # failed on a different replica after the close checkpoint.
            with Session(engine) as session:
                ticket = HypermeshTicket(
                    lease_id=original.id,
                    tenant_id=tenant,
                    device_id=original.device_id,
                    assigned_gateway_id=uuid.uuid4(),
                    client_address="10.0.0.2",
                    status="active",
                    exp=datetime.now(UTC),
                    ticket="old-ticket",
                )
                session.add(ticket)
                session.commit()
                assert not claim_payment_host(
                    engine, tenant, offer.billing_record_id, offer.id
                )
                session.delete(ticket)
                session.commit()
                tunnel = HypermeshTunnel(
                    id=uuid.uuid4(),
                    tenant_id=tenant,
                    lease_id=original.id,
                    device_id=original.device_id,
                    status="allocated",
                    endpoint="127.0.0.1:1",
                    server_public_key="old-peer",
                    allowed_ips="10.0.0.2/32",
                    client_address="10.0.0.2",
                    created_at=datetime.now(UTC),
                )
                session.add(tunnel)
                session.commit()
                assert not claim_payment_host(
                    engine, tenant, offer.billing_record_id, offer.id
                )
                session.delete(tunnel)
                session.commit()
        assert (
            claim_payment_host(engine, tenant, offer.billing_record_id, offer.id)
            is available
        )
        # Releasing capacity must not finish the previous financial claim or
        # change its frozen reservation; Connect still sees SUSPENDED.
        reader = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
        previous = reader.leases_for(tenant)[original.id]
        assert previous.status == original.status
        assert previous.gross_cents == original.gross_cents
        assert previous.ended_at == original.ended_at
        assert previous.close_requested_at == original.close_requested_at
        assert (
            load_lease_delivery(
                engine, tenant, billing_record_id=original.billing_record_id
            ).lease_status
            == original.status.value
        )
        if available:
            assert reader.leases_for(tenant)[offer.id].status is LeaseStatus.PAID
            competing = _lease(tenant, LeaseStatus.OFFERED).model_copy(
                update={"device_id": original.device_id}
            )
            store.leases_for(tenant)[competing.id] = competing
            assert not claim_payment_host(
                engine, tenant, competing.billing_record_id, competing.id
            )
            assert claim_payment_host(
                engine, tenant, offer.billing_record_id, offer.id, release=True
            )
            assert claim_payment_host(
                engine, tenant, competing.billing_record_id, competing.id
            )
    finally:
        engine.dispose()


def test_stop_insert_is_shared_and_passed_stop_is_reused_after_new_start(
    migrated_postgres,
):
    import concurrent.futures
    import threading

    from hypermesh_service.domain.models import CertJob, JobKind, JobStatus

    tenant = _tenant(migrated_postgres)
    first = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    row = _lease(tenant, LeaseStatus.SUSPENDED).model_copy(
        update={"close_requested_at": datetime.now(UTC)}
    )
    first.leases_for(tenant)[row.id] = row
    sibling = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    barrier = threading.Barrier(2)

    def insert(store):
        barrier.wait(timeout=5)
        return leases._enqueue_lease_stop(store, row)

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        a, b = list(pool.map(insert, [first, sibling]))
    assert a.id == b.id
    first.jobs_for(tenant)[a.id] = a.model_copy(update={"status": JobStatus.PASSED})
    next_lease = _lease(tenant, LeaseStatus.PAID).model_copy(
        update={"device_id": row.device_id}
    )
    first.leases_for(tenant)[next_lease.id] = next_lease
    new_start = CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant,
        device_id=row.device_id,
        lease_id=next_lease.id,
        kind=JobKind.LEASE_START,
        created_at=datetime.now(UTC),
    )
    first.jobs_for(tenant)[new_start.id] = new_start
    # A stale replica must not enqueue a later stop after this host's next
    # lease_start. It reuses the original passed result from the database.
    again = leases._enqueue_lease_stop(sibling, row)
    assert again.id == a.id and again.status is JobStatus.PASSED
    assert again.created_at < new_start.created_at
    reader = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert (
        len(
            [
                j
                for j in reader.jobs_for(tenant).values()
                if j.lease_id == row.id and j.kind is JobKind.LEASE_STOP
            ]
        )
        == 1
    )


def test_original_completion_context_is_tenant_scoped_and_fresh(migrated_postgres):
    tenant = _tenant(migrated_postgres)
    writer = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    row = _lease(tenant, LeaseStatus.ENDED)
    writer.leases_for(tenant)[row.id] = row
    reader = HypermeshStore(SqlPersistSession.from_url(migrated_postgres))
    assert not reader.has_lease_completion(tenant, row.id)
    original = leases.record_lease_audit(writer, row, reason="contract_window_complete")
    assert reader.has_lease_completion(tenant, row.id)
    assert not reader.has_lease_completion(uuid.uuid4(), row.id)
    assert not reader.has_lease_completion(tenant, uuid.uuid4())
    assert writer.lease_audit_for(tenant)[original.id].status is LeaseStatus.ENDED
