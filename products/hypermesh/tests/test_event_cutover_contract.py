"""Producer and consumer contracts across the legacy log and HTTP cutover."""

from controlplane_events.contracts import event_contracts
import asyncio
from datetime import UTC, datetime
import json
import uuid

import httpx
import pytest
from controlplane_events.delivery import delivery_body
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.http_consumer import consumer_router
from fastapi import FastAPI
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from hypermesh_service.domain.models import Lease, LeaseStatus
from hypermesh_service.payment_succeeded import build_payment_succeeded_consumer
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore


def _payment_event(tenant, billing_id):
    return ControlPlaneEventEnvelope(
        event_type="payment.succeeded.v3",
        service=event_contracts()["events"]["payment.succeeded.v3"]["owner"],
        tenant_id=tenant,
        payload={
            "tenant_id": str(tenant),
            "billing_record_id": str(billing_id),
            "processor_reference": "fixture-payment",
        },
    )


def _headers(identifier, token):
    return {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Idempotency-Key": str(identifier),
    }


async def test_payment_http_cutover_retains_identity_across_workers(
    migrated_postgres, tmp_path, monkeypatch
):
    tenant, billing_id = uuid.uuid4(), uuid.uuid4()
    lease = Lease(
        id=uuid.uuid4(), tenant_id=tenant, renter_user_id=uuid.uuid4(),
        kind="p1_hardware", status=LeaseStatus.OFFERED, class_id="agx-large",
        created_at=datetime.now(UTC), reserved_hours=1, billing_record_id=billing_id,
    )
    engine = create_engine(migrated_postgres)
    store = HypermeshStore(SqlPersistSession(lambda: Session(engine), engine))
    refunds = []
    blocked = False

    class PaymentOwner:
        async def read_lease_payment(self, *, tenant_id, lease_id):
            assert (tenant_id, lease_id) == (tenant, lease.id)
            return {
                "tenant_id": str(tenant), "lease_id": str(lease.id),
                "billing_record_id": str(billing_id), "status": "succeeded",
                "amount_cents": 1800, "currency": "usdc",
            }

        async def uncharge_undelivered(self, **request):
            nonlocal blocked
            refunds.append(request["idempotency_key"])
            # The domain transition proceeds but the receiver loses its
            # transaction after the Payment owner acknowledges the refund.
            blocked = True

    def worker():
        return build_payment_succeeded_consumer(
            migrated_postgres, HypermeshStore(SqlPersistSession(lambda: Session(engine), engine)),
            payment, blocked=lambda: blocked,
        )

    def accepted_rows():
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(tenant)})
            return db.execute(
                text("SELECT event_id, envelope FROM event_inbox WHERE tenant_id=:tenant"),
                {"tenant": tenant},
            ).all()

    tokens = tmp_path / "producers.json"
    tokens.write_text(json.dumps({event_contracts()["events"]["payment.succeeded.v3"]["owner"]: "payment-fixture", "hypermesh": "other-fixture"}))
    monkeypatch.setenv("EVENT_PRODUCER_TOKENS_FILE", str(tokens))
    payment = PaymentOwner()
    gateway = FastAPI()
    gateway.include_router(consumer_router(), prefix="/api/v1")
    identifier = uuid.uuid4()
    envelope = _payment_event(tenant, billing_id)

    try:
        with engine.begin() as db:
            db.execute(text("INSERT INTO tenants (id,name,is_active) VALUES (:id,:name,true)"),
                       {"id": tenant, "name": f"payment-cutover-{tenant}"})
        store.leases_for(tenant)[lease.id] = lease
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=gateway, raise_app_exceptions=False),
            base_url="http://plane.fixture",
        ) as client:
            async def send(event=envelope, *, token="payment-fixture", key=identifier):
                return await client.post(
                    "/api/v1/internal/events",
                    content=delivery_body(identifier, event),
                    headers=_headers(key, token),
                )

            first = worker()
            gateway.state.event_consumer = first
            try:
                raw_v1 = envelope.model_copy(update={
                    "event_type": "payment.succeeded.v1",
                    "payload": {
                        "tenant_id": str(tenant), "billing_record_id": str(billing_id),
                        "external_transaction_id": "fixture-payment",
                    },
                })
                assert (await send(raw_v1)).status_code == 403
                assert (await send(token="other-fixture")).status_code == 401
                assert (await send(key=uuid.uuid4())).status_code == 400
                mismatch = envelope.model_copy(update={"tenant_id": uuid.uuid4()})
                assert (await send(mismatch)).status_code == 409
                assert accepted_rows() == []
                assert store.lease_by_id(tenant, lease.id).status is LeaseStatus.OFFERED
                assert not refunds

                interrupted = await send()
                assert interrupted.status_code == 500, interrupted.text
                assert accepted_rows() == []
                assert store.lease_by_id(tenant, lease.id).status is LeaseStatus.REFUNDED
                assert len(refunds) == 1
            finally:
                await first.stop()

            blocked = False
            replacement = worker()
            gateway.state.event_consumer = replacement
            try:
                concurrent = await asyncio.gather(send(), send())
                assert all(response.status_code == 200 for response in concurrent)
                assert sorted(response.json()["duplicate"] for response in concurrent) == [False, True]
                assert accepted_rows() == [(identifier, envelope.model_dump(mode="json"))]
                changed = envelope.model_copy(update={"payload": {
                    **envelope.payload, "processor_reference": "different-facts",
                }})
                assert (await send(changed)).status_code == 409
                assert accepted_rows() == [(identifier, envelope.model_dump(mode="json"))]
                assert len(refunds) == 1
            finally:
                await replacement.stop()
    finally:
        engine.dispose()


@pytest.fixture
def legacy_plane_log(migrated_postgres):
    """The historical broker's append and durable delivery columns."""
    engine = create_engine(migrated_postgres)
    with engine.begin() as db:
        db.exec_driver_sql("""
            CREATE TABLE controlplane_events (
                id bigint GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY,
                event_type text NOT NULL, tenant_id uuid, envelope jsonb NOT NULL,
                created_at timestamptz NOT NULL DEFAULT now()
            );
            CREATE TABLE controlplane_event_subscriptions (
                consumer_group text NOT NULL, event_type text NOT NULL, max_attempts integer NOT NULL,
                PRIMARY KEY (consumer_group, event_type)
            );
            CREATE TABLE controlplane_event_deliveries (
                event_id bigint NOT NULL REFERENCES controlplane_events(id),
                consumer_group text NOT NULL, status text NOT NULL, attempts integer NOT NULL,
                max_attempts integer NOT NULL, available_at timestamptz NOT NULL DEFAULT now(),
                claimed_by text, claimed_at timestamptz, lease_expires_at timestamptz,
                last_error text, delivered_at timestamptz, updated_at timestamptz NOT NULL DEFAULT now(),
                PRIMARY KEY (consumer_group, event_id)
            );
        """)
    try:
        yield engine
    finally:
        with engine.begin() as db:
            db.exec_driver_sql("""
                DROP TABLE controlplane_event_deliveries, controlplane_event_subscriptions,
                           controlplane_events
            """)
        engine.dispose()


async def test_owner_relay_cutover_preserves_legacy_cursor_on_rollback(
    legacy_plane_log, monkeypatch,
):
    from controlplane_events import http_inbox
    from controlplane_events.contracts import event_contracts
    from controlplane_events.outbox import enqueue
    from controlplane_events.routing_consumer import dispatch_controlplane_envelope
    from fastapi.testclient import TestClient
    from pydantic import BaseModel

    from hypermesh_service.owner_event_relay import relay_owner_batch, start_owner_event_relay
    from hypermesh_service.transactional_events import projected_event, transition
    from test_transactional_events import projection, KEY

    db_engine = legacy_plane_log
    tenant = uuid.uuid4()
    legacy_group = "hypermesh-service-controlplane-events"
    payment_v1 = _payment_event(tenant, uuid.uuid4()).model_copy(update={
        "event_type": "payment.succeeded.v1",
        "payload": {
            "tenant_id": str(tenant), "billing_record_id": str(uuid.uuid4()),
            "external_transaction_id": "legacy-fixture",
        },
    })
    table, device = projection("device_enrolled")
    device["tenant_id"] = str(tenant)
    with transition(table, KEY):
        owner_id, old_producer_event = projected_event(table, device)
    assert old_producer_event.service == "hypermesh"

    # Keep the old producer's envelope byte shape as JSON, including the
    # original integer identity and retry state from the legacy broker.
    with db_engine.begin() as db:
        db.execute(text("INSERT INTO controlplane_event_subscriptions VALUES (:group, :kind, 5)"),
                   {"group": legacy_group, "kind": payment_v1.event_type})
        for attempt, state in enumerate(("delivered", "claimed", "pending"), start=1):
            identifier = db.scalar(text("""
                INSERT INTO controlplane_events (event_type,tenant_id,envelope)
                VALUES (:kind,:tenant,CAST(:envelope AS jsonb)) RETURNING id
            """), {"kind": payment_v1.event_type, "tenant": tenant,
                   "envelope": payment_v1.model_dump_json()})
            db.execute(text("""
                INSERT INTO controlplane_event_deliveries
                    (event_id,consumer_group,status,attempts,max_attempts,claimed_by,
                     claimed_at,lease_expires_at,last_error,delivered_at)
                VALUES (:id,:group,:state,:attempt,5,:worker,
                        CASE WHEN :state='claimed' THEN now() END,
                        CASE WHEN :state='claimed' THEN now()+interval '1 minute' END,
                        :error,CASE WHEN :state='delivered' THEN now() END)
            """), {"id": identifier, "group": legacy_group, "state": state, "attempt": attempt,
                   "worker": "legacy-worker" if state == "claimed" else None,
                   "error": "retry scheduled" if state == "pending" else None})
        with Session(bind=db) as session:
            enqueue(session, old_producer_event, event_id=owner_id)
            session.flush()
        db.exec_driver_sql("""
            ALTER TABLE controlplane_events ADD CONSTRAINT legacy_write_block
            CHECK (event_type = 'payment.succeeded.v1')
        """)

    def legacy_state():
        with db_engine.connect() as db:
            return (
                db.execute(text("SELECT * FROM controlplane_event_subscriptions ORDER BY consumer_group")).all(),
                db.execute(text("SELECT * FROM controlplane_event_deliveries ORDER BY event_id")).all(),
                db.execute(text("SELECT id, envelope FROM controlplane_events WHERE event_type=:kind ORDER BY id"),
                           {"kind": payment_v1.event_type}).all(),
            )

    def acknowledgements(event_id):
        with db_engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id',:tenant,true)"),
                       {"tenant": str(tenant)})
            return db.execute(text("""
                SELECT src.delivered_at, dst.event_id
                FROM service_outbox src LEFT JOIN event_inbox dst ON dst.event_id=src.id
                WHERE src.id=:id
            """), {"id": event_id}).one()

    original = legacy_state()
    assert [row.status for row in original[1]] == ["delivered", "claimed", "pending"]
    assert acknowledgements(owner_id) == (None, None)

    tokens = {"hypermesh": "old-plane-fixture", "hypermesh-plane": "new-plane-fixture"}

    def inbox(mode):
        monkeypatch.setenv("EVENTS_LEGACY_LOG_FORWARD", mode)
        return TestClient(http_inbox.create_app(engine=db_engine, producers=tokens),
                          raise_server_exceptions=False)

    def post(client, identifier, envelope, token):
        return client.post("/events", content=delivery_body(identifier, envelope),
                           headers=_headers(identifier, token))

    with inbox("1") as client:
        def forward_blocked(identifier, envelope):
            response = post(client, identifier, envelope, tokens[envelope.service])
            assert response.status_code == 500
            raise RuntimeError("legacy append failed")

        with pytest.raises(RuntimeError, match="legacy append failed"):
            relay_owner_batch(db_engine, tenant, forward_blocked)

    assert acknowledgements(owner_id) == (None, None)
    assert legacy_state() == original

    # Roll back to the historical subscriber with HTTP delivery inactive.
    # Starting the receiver in its prior mode does not replay the legacy log.
    with inbox("0"):
        monkeypatch.delenv("HYPERMESH_EVENTS_INGEST_URL", raising=False)
        monkeypatch.delenv("HYPERMESH_EVENTS_PRODUCER_TOKEN_FILE", raising=False)
        monkeypatch.delenv("HYPERMESH_EVENTS_PRODUCER_TOKEN", raising=False)
        assert start_owner_event_relay(str(db_engine.url), asyncio.Event()) is None
        assert acknowledgements(owner_id) == (None, None)
        assert legacy_state() == original

    with db_engine.begin() as db:
        db.exec_driver_sql("ALTER TABLE controlplane_events DROP CONSTRAINT legacy_write_block")

    with inbox("1") as client:
        new_producer = old_producer_event.model_copy(update={"service": "hypermesh-plane"})
        refused = post(client, owner_id, new_producer, tokens["hypermesh"])
        assert refused.status_code == 401
        assert acknowledgements(owner_id) == (None, None)

        def lost_ack(identifier, envelope):
            assert identifier == owner_id
            response = post(client, identifier, envelope, tokens[envelope.service])
            assert response.status_code == 200 and response.json()["duplicate"] is False
            raise TimeoutError("committed acknowledgement lost")

        with pytest.raises(TimeoutError, match="committed acknowledgement lost"):
            relay_owner_batch(db_engine, tenant, lost_ack)
        assert acknowledgements(owner_id) == (None, owner_id)

        def redeliver(identifier, envelope):
            assert identifier == owner_id
            response = post(client, identifier, envelope, tokens[envelope.service])
            assert response.status_code == 200 and response.json()["duplicate"] is True

        assert relay_owner_batch(db_engine, tenant, redeliver) == 1
        assert relay_owner_batch(db_engine, tenant, redeliver) == 0
        assert post(client, owner_id, new_producer, tokens["hypermesh-plane"]).status_code == 409

    assert acknowledgements(owner_id).delivered_at is not None
    assert legacy_state() == original
    with db_engine.connect() as db:
        appended_id, appended = db.execute(text("""
            SELECT id,envelope FROM controlplane_events WHERE event_type=:kind
        """), {"kind": old_producer_event.event_type}).one()
    assert appended_id > original[2][-1].id
    assert appended == old_producer_event.model_dump(mode="json")

    # The wire body appended through HTTP still dispatches on the old log's
    # integer identity and the original producer and tenant fields.
    class LegacyDevice(BaseModel):
        tenant_id: uuid.UUID
        device_id: uuid.UUID

    received = []

    async def existing_consumer(envelope, payload):
        received.append((envelope.bus_event_id, envelope.service, payload.tenant_id, payload.device_id))

    assert old_producer_event.event_type in event_contracts()["events"]
    await dispatch_controlplane_envelope(
        json.dumps(appended).encode(),
        {old_producer_event.event_type: (LegacyDevice, existing_consumer)},
        bus_event_id=appended_id,
        strict=True,
    )
    assert received == [(appended_id, "hypermesh", tenant, KEY)]
