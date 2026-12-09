"""Lease facts reach payment, and a missing wallet cannot undo a paid lease."""
import asyncio
import uuid

from hypermesh_service.lease_outcome_relay import (
    configured_sender, destination_url, run_lease_outcome_relay, start_lease_outcome_relay,
)
from hypermesh_service.lease_outcomes import enqueue_lease_outcome


class _Mappings:
    def __init__(self, row):
        self.row = row

    def mappings(self):
        return self

    def first(self):
        return self.row

    def scalar(self):
        return None


class _Session:
    def __init__(self, row):
        self.row = row
        self.calls = 0

    def execute(self, statement, params=None):
        self.calls += 1
        return _Mappings(self.row if self.calls == 1 else None)


def _paid_lease(**extra):
    observed = '2026-11-06T12:00:00+00:00'
    lease = {
        'billing_record_id': str(uuid.uuid4()),
        'status': 'ended',
        'ended_at': observed,
        'activated_at': observed,
        'kind': 'p1_hardware',
        'gross_cents': 25,
    }
    lease.update(extra)
    return lease


def test_missing_wallet_does_not_raise_after_the_lease_is_paid():
    session = _Session({'lease': _paid_lease(), 'wallet': None, 'host_org': str(uuid.uuid4())})
    assert enqueue_lease_outcome(session, uuid.uuid4(), uuid.uuid4()) is None
    assert session.calls == 1


def test_paid_lease_with_wallet_is_enqueued(monkeypatch):
    seen = {}

    def capture(session, envelope, *, event_id):
        seen['event_id'] = event_id
        seen['payload'] = envelope.payload

    monkeypatch.setattr('hypermesh_service.lease_outcomes.enqueue', capture)
    tenant, lease, org = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    session = _Session({'lease': _paid_lease(), 'wallet': 'host-wallet', 'host_org': str(org)})
    enqueue_lease_outcome(session, tenant, lease)
    assert seen['payload']['host_wallet'] == 'host-wallet'
    assert seen['payload']['outcome'] == 'ended'


def test_relay_uses_payment_owner_events(monkeypatch):
    from controlplane_api.config import settings

    expected = 'https://payment.example/api/v1/payments/internal/lease-outcomes'
    monkeypatch.setenv('HYPERMESH_PAYMENT_PROVIDER_URL', 'https://payment.example/')
    monkeypatch.delenv('HYPERMESH_LEASE_OUTCOME_URL', raising=False)
    assert destination_url() == expected

    monkeypatch.delenv('HYPERMESH_PAYMENT_PROVIDER_URL')
    assert destination_url() == ''

    monkeypatch.setenv('HYPERMESH_LEASE_OUTCOME_URL', 'https://relay.example/events')
    assert destination_url() == 'https://relay.example/events'


def test_relay_stays_idle_without_a_producer_token(monkeypatch):
    monkeypatch.setenv('HYPERMESH_LEASE_OUTCOME_URL', 'http://127.0.0.1:9/internal/events')
    monkeypatch.delenv('HYPERMESH_EVENT_PRODUCER_TOKEN', raising=False)
    monkeypatch.delenv('HYPERMESH_EVENT_PRODUCER_TOKEN_FILE', raising=False)
    assert configured_sender() is None
    assert start_lease_outcome_relay('postgresql://plane@127.0.0.1/hypermesh', asyncio.Event()) is None


def test_configured_relay_isolates_failed_tenant_and_keeps_retry_state(monkeypatch):
    calls = []
    tenants = [uuid.uuid4(), uuid.uuid4()]

    def relay(engine, tenant, sender):
        calls.append(tenant)
        if tenant == tenants[0]:
            raise RuntimeError('receiver unavailable')

    class _Engine:
        def connect(self):
            return self
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def scalars(self, query):
            return self
        def all(self):
            return tenants
        def dispose(self):
            calls.append('disposed')

    class Stop:
        def is_set(self):
            return False
        async def wait(self):
            raise TimeoutError

    monkeypatch.setattr('sqlalchemy.create_engine', lambda *args, **kwargs: _Engine())
    monkeypatch.setattr('hypermesh_service.lease_outcome_relay.relay_lease_batch', relay)
    asyncio.run(run_lease_outcome_relay('postgresql://plane@127.0.0.1/hypermesh', object(), Stop(), rounds=2))
    assert calls == [tenants[0], tenants[1], tenants[1], 'disposed']


def test_relay_pauses_and_does_not_acknowledge_a_dispatch_during_guard_block(monkeypatch):
    state = {'blocked': True, 'sent': 0, 'acked': 0, 'queries': 0}
    tenant = uuid.uuid4()
    class Engine:
        def connect(self):
            return self
        def __enter__(self):
            return self
        def __exit__(self, *args):
            pass
        def scalars(self, query):
            state['queries'] += 1
            return self
        def all(self):
            return [tenant]
        def dispose(self):
            pass
    class Stop:
        def is_set(self):
            return False
        async def wait(self):
            state['blocked'] = False
            raise TimeoutError
    def send(*args):
        state['sent'] += 1
        if state['sent'] == 1:
            state['blocked'] = True
    def relay(engine, tenant, sender):
        sender(uuid.uuid4(), object())
        state['acked'] += 1
    monkeypatch.setattr('sqlalchemy.create_engine', lambda *a, **kw: Engine())
    monkeypatch.setattr('hypermesh_service.lease_outcome_relay.relay_lease_batch', relay)
    asyncio.run(run_lease_outcome_relay('postgresql://plane@localhost/db', send, Stop(),
                                      rounds=3, blocked=lambda: state['blocked']))
    assert state == {'blocked': False, 'sent': 2, 'acked': 1, 'queries': 2}


def test_payment_relay_leaves_other_outbox_events_pending(postgres_sync_url):
    import json
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    from hypermesh_service.lease_outcome_relay import relay_lease_batch
    from controlplane_events.envelope import ControlPlaneEventEnvelope
    from controlplane_events.payloads.lease_outcome import LEASE_OUTCOME_V1
    schema = 'relay_' + uuid.uuid4().hex
    admin = create_engine(postgres_sync_url)
    with admin.begin() as db:
        db.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
    scoped = create_engine(make_url(postgres_sync_url).update_query_dict({'options': f'-csearch_path={schema}'}))
    tenant, unrelated, outcome = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    payload = dict(tenant_id=str(tenant), lease_id=str(uuid.uuid4()),
                   billing_record_id=str(uuid.uuid4()), host_org_id=str(uuid.uuid4()),
                   host_wallet='wallet', kind='p1_hardware', outcome='ended',
                   certification='passed', delivered_cents=25,
                   observed_at='2026-11-06T12:00:00+00:00')
    envelope = ControlPlaneEventEnvelope(event_type=LEASE_OUTCOME_V1, service='hypermesh-plane',
                                         tenant_id=tenant, payload=payload).model_dump(mode='json')
    try:
        from test_transactional_events import projection, KEY
        from hypermesh_service.transactional_events import projected_event, transition
        from hypermesh_service.owner_event_relay import relay_owner_batch
        table, device = projection('device_enrolled')
        device['tenant_id'] = str(tenant)
        with transition(table, KEY):
            _, device_event = projected_event(table, device)
        with scoped.begin() as db:
            db.exec_driver_sql('CREATE TABLE service_outbox(id uuid PRIMARY KEY, tenant_id uuid, envelope jsonb, created_at timestamptz DEFAULT now(), delivered_at timestamptz)')
            for event_id, body in [(unrelated, device_event.model_dump(mode='json')), (outcome, envelope)]:
                db.execute(text('INSERT INTO service_outbox(id,tenant_id,envelope) VALUES (:id,:tenant,CAST(:body AS jsonb))'),
                           {'id': event_id, 'tenant': tenant, 'body': json.dumps(body)})
        sent = []
        assert relay_lease_batch(scoped, tenant, lambda event_id, event: sent.append(event_id)) == 1
        assert sent == [outcome]
        with scoped.connect() as db:
            pending = db.execute(text('SELECT id FROM service_outbox WHERE delivered_at IS NULL')).scalars().all()
            assert pending == [unrelated]
        def unavailable(*args):
            raise RuntimeError('receiver unavailable')
        import pytest
        with pytest.raises(RuntimeError):
            relay_owner_batch(scoped, tenant, unavailable)
        assert relay_owner_batch(scoped, tenant, lambda event_id, event: sent.append(event_id)) == 1
        assert sent == [outcome, unrelated]
        assert relay_owner_batch(scoped, tenant, lambda *args: None) == 0
    finally:
        scoped.dispose()
        with admin.begin() as db:
            db.exec_driver_sql(f'DROP SCHEMA "{schema}" CASCADE')
        admin.dispose()
