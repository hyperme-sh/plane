"""Wire compatibility across Plane's versioned lease boundaries."""

from controlplane_events.contracts import event_contracts
from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import uuid

import pytest
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events import http_inbox, http_relay
from controlplane_events.inbox import receive
from controlplane_events.payloads.lease_outcome import LEASE_OUTCOME_V1
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from conftest import (
    DEFAULT_RENTER_SUB,
    agent_headers,
    allow_p2_checkout,
    enroll_seed_secret,
    internal_settle_headers,
)
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_HOST_ORG_ID
from hypermesh_service.domain.models import Lease, LeaseStatus
from hypermesh_service.events import LEASE_ENDED_V1
from hypermesh_service.lease_outcome_relay import configured_sender, relay_lease_batch
from hypermesh_service.owner_event_relay import relay_owner_batch
from hypermesh_service.persist import SqlPersistSession
from hypermesh_service.store import HypermeshStore
from hypermesh_service.transactional_events import transition
from hypermesh_service.payment_succeeded import build_payment_succeeded_consumer
from hypermesh_service.seed import CATALOG_LLAMA_8B, FYBER_TEST_GATEWAY_ID, LLAMA_8B_HASH, MARKETPLACE_TENANT_ID
from hypermesh_service.ticket import TicketNotReady, honor_ticket
from test_lease_ticket import _activate, _gateway_headers


@pytest.fixture
def _stub_missing_billing_owner():
    # This suite injects its own payment owner and also runs without the
    # optional billing extension.
    pass


@pytest.fixture
def payment_client():
    class PaymentOwner:
        def __init__(self):
            self.record = None
            self.refunds = []

        async def read_lease_payment(self, *, tenant_id, lease_id):
            assert str(tenant_id) == self.record["tenant_id"]
            assert str(lease_id) == self.record["lease_id"]
            return self.record

        async def uncharge_undelivered(self, **request):
            self.refunds.append(request)

    return PaymentOwner()


@pytest.mark.parametrize("notification_first", ["callback", "event"])
@pytest.mark.parametrize("terminal", ["cancel", "expire"])
async def test_mixed_payment_host_and_gateway_contract(
    http_client, app, tenant_headers, event_sink, notification_first, terminal
):
    tenant = MARKETPLACE_TENANT_ID
    store = app.state.hm_store
    allow_p2_checkout(store)
    clock = datetime.now(UTC)
    offer = Lease(
        id=uuid.uuid4(), tenant_id=tenant, renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        kind="p2_loaded_model", catalog_id=CATALOG_LLAMA_8B, status=LeaseStatus.OFFERED,
        class_id="", device_id=FYBER_AGX_DEVICE_ID, host_org_id=FYBER_HOST_ORG_ID,
        created_at=clock, reserved_hours=1, billing_record_id=uuid.uuid4(),
        contract_id=uuid.uuid4(), contract_until=clock + timedelta(hours=2),
    )
    lease_id = offer.id
    store.leases_for(tenant)[lease_id] = offer
    app.state.payment_client.record = {
        "tenant_id": str(tenant),
        "lease_id": str(lease_id),
        "billing_record_id": str(offer.billing_record_id),
        "status": "succeeded",
        "amount_cents": 1800,
        "currency": "usdc",
        "actor_sub": DEFAULT_RENTER_SUB,
    }
    # Old callbacks can include a quoted amount; only the authenticated owner
    # determines the settled amount. The v3 wake-up can be identity-only.
    payload = {"tenant_id": str(tenant), "billing_record_id": str(offer.billing_record_id)}

    async def callback():
        response = await http_client.post(
            "/api/v1/hypermesh/internal/payment-succeeded",
            headers=internal_settle_headers(tenant),
            json={**payload, "amount_cents": 1},
        )
        assert response.status_code == 200, response.text

    async def event():
        envelope = ControlPlaneEventEnvelope(
            event_type="payment.succeeded.v3",
            service=event_contracts()["events"]["payment.succeeded.v3"]["owner"],
            tenant_id=tenant,
            payload=payload,
        )
        consumer = build_payment_succeeded_consumer(
            "postgresql://localhost/fixture", app.state.hm_store, app.state.payment_client
        )
        try:
            model, handle = consumer.routes[envelope.event_type]
            await handle(envelope, model.model_validate(envelope.payload))
        finally:
            await consumer.stop()

    if notification_first == "callback":
        await callback()
        await event()
    else:
        await event()
        await callback()

    assert store.leases_for(tenant)[lease_id].gross_cents == 1800
    host = agent_headers(tenant_headers, await enroll_seed_secret(http_client, tenant_headers))
    start = await _activate(http_client, tenant_headers, str(lease_id), host)
    gateway, _ = await _gateway_headers(http_client, tenant_headers)

    async def pull():
        response = await http_client.get("/api/v1/hypermesh/gateway/tickets", headers=gateway)
        assert response.status_code == 200, response.text
        return response.json()

    before = await pull()
    (ticket,) = before["tickets"]
    bearer = ticket["ticket"]
    assert honor_ticket(bearer, gateway_id=FYBER_TEST_GATEWAY_ID).lease_id == lease_id
    assert ticket["lease_id"] == str(lease_id)
    assert sum(event["event_type"] == "hypermesh.lease.started.v1" for event in event_sink) == 1

    if terminal == "cancel":
        close = await http_client.post(
            f"/api/v1/hypermesh/leases/{lease_id}/close", headers=internal_settle_headers(tenant)
        )
        assert close.status_code == 200, close.text
        assert close.json()["status"] == "refunded"
    else:
        tickets = app.state.hm_store.tickets_for(tenant)
        tickets[lease_id] = tickets[lease_id].model_copy(
            update={"exp": datetime.now(UTC) - timedelta(seconds=1)}
        )

    revoked = await pull()
    assert revoked["tickets"] == []
    assert str(lease_id) in revoked["revoked_lease_ids"]
    with pytest.raises(TicketNotReady):
        honor_ticket(bearer, gateway_id=FYBER_TEST_GATEWAY_ID, revoked_lease_ids={lease_id})

    # The old Host result shape and repeated Payment wake-ups must not
    # mint another ticket after either terminal boundary.
    replay = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start['job_id']}/result",
        headers=host,
        json={"passed": True, "image_hash": LLAMA_8B_HASH},
    )
    assert replay.status_code == 200, replay.text
    await callback()
    await event()
    after = await pull()
    assert after["tickets"] == []
    assert after["revoked_lease_ids"] == revoked["revoked_lease_ids"]
    refunds = app.state.payment_client.refunds
    if terminal == "cancel":
        (refund,) = refunds
        assert refund["billing_record_id"] == offer.billing_record_id
        assert refund["reserved_cents"] == 1800
    else:
        assert refunds == []


@pytest.mark.parametrize("owner_transport", ["http", "colocated"])
def test_committed_lease_outcomes_recover_after_lost_ack(
    migrated_postgres, monkeypatch, owner_transport
):

    engine = create_engine(migrated_postgres)
    tenant = uuid.uuid4()
    clock = datetime.now(UTC)
    lease = Lease(
        id=uuid.uuid4(), tenant_id=tenant, renter_user_id=uuid.uuid4(),
        kind="p1_hardware", status=LeaseStatus.ACTIVE, class_id="agx-large",
        host_org_id=uuid.uuid4(), reserved_hours=1, created_at=clock - timedelta(hours=1),
        activated_at=clock - timedelta(hours=1), billing_record_id=uuid.uuid4(),
        payment_currency="usd", gross_cents=1800,
    )

    class Interrupted(Session):
        def commit(self):
            raise RuntimeError("writer stopped before commit")

    def finish(store):
        with transition("leases", lease.id):
            return store.claim_lease_transition(
                tenant, lease.id, expect_status=LeaseStatus.SUSPENDED,
                status=LeaseStatus.ENDED, ended_at=clock, gross_cents=1800,
            )

    def rows(table):
        with engine.begin() as db:
            db.execute(text("SELECT set_config('app.current_tenant_id', :tenant, true)"),
                       {"tenant": str(tenant)})
            if table == "service_outbox":
                sql = "SELECT id, envelope, delivered_at FROM service_outbox WHERE tenant_id=:tenant"
            else:
                sql = "SELECT event_id, envelope FROM event_inbox WHERE tenant_id=:tenant"
            return db.execute(text(sql), {"tenant": tenant}).all()

    try:
        with engine.begin() as db:
            db.execute(text("INSERT INTO tenants (id,name,is_active) VALUES (:id,:name,true)"),
                       {"id": tenant, "name": f"mixed-contract-{tenant}"})
        store = HypermeshStore(SqlPersistSession(lambda: Session(engine), engine))
        store.leases_for(tenant)[lease.id] = lease
        initial = rows("service_outbox")
        assert len(initial) == 1
        assert initial[0].envelope["payload"]["outcome"] == "started"

        assert store.claim_lease_transition(
            tenant, lease.id, expect_status=LeaseStatus.ACTIVE,
            status=LeaseStatus.SUSPENDED, close_requested_at=clock,
        )
        interrupted = HypermeshStore(SqlPersistSession(lambda: Interrupted(engine), engine))
        with pytest.raises(RuntimeError, match="writer stopped before commit"):
            finish(interrupted)
        pending = store.lease_by_id(tenant, lease.id)
        assert pending.status is LeaseStatus.SUSPENDED
        assert pending.ended_at is None
        assert rows("service_outbox") == initial

        assert finish(store)
        # A fresh replica retry after the commit observes the terminal lease
        # and neither changes it nor appends a second settlement fact.
        restarted = HypermeshStore(SqlPersistSession(lambda: Session(engine), engine))
        assert not finish(restarted)
        assert restarted.lease_by_id(tenant, lease.id).status is LeaseStatus.ENDED
        committed = rows("service_outbox")
        by_type = {}
        for row in committed:
            by_type.setdefault(row.envelope["event_type"], set()).add(row.id)
        payment_facts = {
            row.envelope["payload"]["outcome"]: row.envelope["payload"]
            for row in committed if row.id in by_type[LEASE_OUTCOME_V1]
        }
        assert set(payment_facts) == {"started", "ended"}
        assert payment_facts["ended"]["lease_id"] == str(lease.id)
        assert payment_facts["ended"]["billing_record_id"] == str(lease.billing_record_id)
        assert payment_facts["ended"]["delivered_cents"] == 1800
        assert {kind: len(ids) for kind, ids in by_type.items()} == {
            LEASE_OUTCOME_V1: 2, LEASE_ENDED_V1: 1,
        }

        monkeypatch.setenv("EVENTS_LEGACY_LOG_FORWARD", "0")
        monkeypatch.setenv("HYPERMESH_LEASE_OUTCOME_URL", "https://payment.fixture/internal/events")
        monkeypatch.setenv("HYPERMESH_EVENT_PRODUCER_TOKEN", "payment-fixture")
        monkeypatch.delenv("HYPERMESH_EVENT_PRODUCER_TOKEN_FILE", raising=False)
        calls = {"payment": [], "owner": []}
        duplicates = {"payment": [], "owner": []}
        lost = {"payment", "owner"}

        with (
            TestClient(http_inbox.create_app(engine=engine, producers={"hypermesh-plane": "payment-fixture"})) as payment,
            TestClient(http_inbox.create_app(engine=engine, producers={"hypermesh": "owner-fixture"})) as owner,
        ):
            def observe(destination, identifier, duplicate):
                calls[destination].append(identifier)
                duplicates[destination].append(duplicate)
                if destination in lost:
                    lost.remove(destination)
                    raise TimeoutError("committed acknowledgement lost")

            class InProcessHttp:
                def open(self, request, *, timeout):
                    method, path = request.get_method(), request.selector
                    if request.host == "payment.fixture":
                        assert path == "/internal/events"
                        destination, client = "payment", payment
                    else:
                        assert request.host == "events.fixture" and path == "/events"
                        destination, client = "owner", owner
                    response = client.request(method, "/events", content=request.data,
                                              headers=dict(request.header_items()))
                    assert response.status_code == 200, response.text
                    reply = response.json()
                    assert reply["committed"] is True
                    observe(destination, uuid.UUID(reply["event_id"]), reply["duplicate"])
                    return nullcontext(SimpleNamespace(status=response.status_code))

            monkeypatch.setattr(http_relay, "build_opener", lambda *args: InProcessHttp())
            payment_sender = configured_sender()
            assert payment_sender is not None

            def colocated(identifier, envelope):
                created = receive(engine, identifier, envelope, producer="hypermesh")
                observe("owner", identifier, not created)

            owner_sender = (
                http_relay.HttpEventSender("https://events.fixture/events", "owner-fixture")
                if owner_transport == "http" else colocated
            )

            for destination, relay, sender, accepted in (
                ("payment", relay_lease_batch, payment_sender, by_type[LEASE_OUTCOME_V1]),
                ("owner", relay_owner_batch, owner_sender, by_type[LEASE_ENDED_V1]),
            ):
                with pytest.raises((TimeoutError, http_relay.TransientDeliveryError)):
                    relay(engine, tenant, sender)
                assert all(row.delivered_at is None for row in rows("service_outbox")
                           if row.id in accepted)
                assert calls[destination][0] in {row.event_id for row in rows("event_inbox")}
                assert relay(engine, tenant, sender) == len(accepted)
                assert calls[destination][0] == calls[destination][1]
                assert set(calls[destination]) == accepted
                assert duplicates[destination] == [False, True] + [False] * (len(accepted) - 1)
                assert relay(engine, tenant, sender) == 0

        assert all(row.delivered_at is not None for row in rows("service_outbox"))
        assert {row.event_id for row in rows("event_inbox")} == {row.id for row in committed}
    finally:
        engine.dispose()
