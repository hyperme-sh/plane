"""HTTP delivery only acknowledges supported, committed owner events."""

import asyncio
from types import SimpleNamespace as NS
import uuid
import pytest
from hypermesh_service import owner_event_relay as relay
from hypermesh_service.transactional_events import projected_event, transition
from test_transactional_events import projection, KEY, TENANT


def test_http_worker_configuration_and_filter(monkeypatch, tmp_path):
    monkeypatch.delenv("HYPERMESH_EVENTS_PRODUCER_TOKEN", raising=False)
    monkeypatch.delenv("HYPERMESH_EVENTS_PRODUCER_TOKEN_FILE", raising=False)
    monkeypatch.setenv(
        "HYPERMESH_EVENTS_INGEST_URL", "https://events.example/internal/events"
    )
    assert (
        relay.start_owner_event_relay(
            "postgresql://owner@localhost/db", asyncio.Event()
        )
        is None
    )
    token = tmp_path / "producer-token"
    token.write_text("unit-token")
    monkeypatch.setenv("HYPERMESH_EVENTS_PRODUCER_TOKEN_FILE", str(token))
    calls = []

    async def run(*args, **kwargs):
        calls.append((args, kwargs))

    monkeypatch.setattr(relay, "run_lease_outcome_relay", run)

    async def start():
        stop = asyncio.Event()
        await relay.start_owner_event_relay("postgresql://owner@localhost/db", stop)
        assert calls[0][0][2] is stop
        assert calls[0][1]["batch"] is relay.relay_owner_batch

    asyncio.run(start())
    monkeypatch.setenv(
        "HYPERMESH_EVENTS_INGEST_URL", "http://events.example/internal/events"
    )
    with pytest.raises(ValueError):
        relay.start_owner_event_relay(
            "postgresql://owner@localhost/db", asyncio.Event()
        )


@pytest.mark.parametrize("failure", [False, True])
def test_sender_failure_keeps_events_pending_and_retries_same_id(failure):
    table, payload = projection("device_enrolled")
    with transition(table, KEY):
        identifier, envelope = projected_event(table, payload)

    class Database:
        delivered = False
        pending = False

        def begin(self):
            return self

        def __enter__(self):
            return self

        def __exit__(self, exc, *args):
            if exc is None:
                self.delivered = self.pending
            self.pending = self.delivered

        def execute(self, statement, params):
            sql = str(statement)
            if sql.startswith("SELECT id,envelope"):
                assert "FOR UPDATE SKIP LOCKED" in sql
                assert params["tenant"] == TENANT
                assert "hypermesh.lease.outcome.v1" not in params["event_types"]
                rows = (
                    []
                    if self.delivered
                    else [(identifier, envelope.model_dump(mode="json"))]
                )
                return NS(all=lambda: rows)
            if sql.startswith("UPDATE"):
                self.pending = True

    db = Database()
    sent = []

    def send(event_id, event):
        sent.append(event_id)
        if failure:
            raise RuntimeError("receiver unavailable")

    if failure:
        with pytest.raises(RuntimeError):
            relay.relay_owner_batch(db, TENANT, send)
        assert not db.delivered
    else:
        assert relay.relay_owner_batch(db, TENANT, send) == 1
        assert db.delivered
    failure = False
    expected = int(not db.delivered)
    assert relay.relay_owner_batch(db, TENANT, send) == expected
    assert db.delivered
    assert set(sent) == {identifier}


@pytest.mark.parametrize(
    "kind",
    [
        "lease_active",
        "lease_ended",
        "lease_failed",
        "device_enrolled",
        "device_deenrolled",
        "cert_passed",
        "cert_failed",
        "instance_failed",
    ],
)
async def test_registered_owner_is_accepted_by_http_inbox(kind, monkeypatch):
    import httpx
    from controlplane_events import http_inbox
    from controlplane_events.delivery import delivery_body

    table, payload = projection(kind)
    with transition(table, KEY):
        identifier, envelope = projected_event(table, payload)
    calls = []

    def receive(engine, event_id, event, *, producer, forward):
        assert forward is None
        calls.append((event_id, producer))
        return True

    monkeypatch.setattr(http_inbox, "receive", receive)
    monkeypatch.setenv("EVENTS_LEGACY_LOG_FORWARD", "0")
    app = http_inbox.create_app(engine=object(), producers={
        "hypermesh": "owner-token", "hypermesh-plane": "plane-token",
        "user-service": "wrong-owner-token",
    })
    async with app.router.lifespan_context(app), httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://events.test"
    ) as client:
        response = await client.post(
            "/events",
            content=delivery_body(identifier, envelope),
            headers={
                "Authorization": "Bearer owner-token",
                "Idempotency-Key": str(identifier),
                "Content-Type": "application/json",
            },
        )
        assert response.status_code == 200, response.text
        assert response.json()["committed"] is True
        alias = envelope.model_copy(update={"service": "hypermesh-plane"})
        accepted = await client.post(
            "/events", content=delivery_body(identifier, alias),
            headers={"Authorization":"Bearer plane-token", "Idempotency-Key":str(identifier),
                     "Content-Type":"application/json"},
        )
        assert accepted.status_code == 200
        invalid = envelope.model_copy(update={"service": "user-service"})
        refused = await client.post(
            "/events",
            content=delivery_body(identifier, invalid),
            headers={
                "Authorization": "Bearer wrong-owner-token",
                "Idempotency-Key": str(identifier),
                "Content-Type": "application/json",
            },
        )
        assert refused.status_code == 403
    assert calls == [(identifier, "hypermesh"), (identifier, "hypermesh-plane")]
