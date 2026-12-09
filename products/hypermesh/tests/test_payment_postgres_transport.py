"""Mocked owner transactions: failed commits never acknowledge payment delivery."""
from controlplane_events.contracts import event_contracts
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.payloads.payment_events import PaymentSucceededPayload
from hypermesh_service import payment_succeeded as payments


class InboxEngine:
    def __init__(self):
        self.committed = {}
        self.fail_commit = False
        self.order = []

    @asynccontextmanager
    async def begin(self):
        pending = dict(self.committed)
        async def execute(*args):
            pass
        async def scalar(statement, values):
            if str(statement).lstrip().startswith('INSERT INTO event_inbox'):
                if values['id'] in pending:
                    return None
                self.order.append('claim')
                pending[values['id']] = values['envelope']
                return values['id']
            return pending[values['id']]
        try:
            yield SimpleNamespace(execute=execute, scalar=scalar)
            if pending != self.committed:
                if self.fail_commit:
                    raise RuntimeError('commit failed')
                self.order.append('commit')
            self.committed = pending
        except BaseException:
            self.order.append('rollback')
            raise


def delivery(monkeypatch, *, blocked=lambda: False):
    from controlplane_events import http_consumer
    engine = InboxEngine()
    monkeypatch.setattr(http_consumer, 'create_async_engine', lambda *a, **kw: engine)
    def bounded_engine(url, **options):
        assert url == 'postgresql+asyncpg://unit/unused'
        assert options['pool_size'] == 1
        assert options['max_overflow'] == 0
        return engine
    monkeypatch.setattr(payments, 'create_async_engine', bounded_engine)
    applied = AsyncMock(side_effect=lambda *a: engine.order.append('handle'))
    monkeypatch.setattr(payments, 'apply_payment_succeeded', applied)
    consumer = payments.resolve_payment_consumer(store=SimpleNamespace(),
        database_url='postgresql://unit/unused', blocked=blocked)
    tenant = uuid.uuid4()
    payload = PaymentSucceededPayload(tenant_id=tenant, billing_record_id=uuid.uuid4(),
        amount_cents=1800, currency='usd', user_id=uuid.uuid4())
    envelope = ControlPlaneEventEnvelope(event_type='payment.succeeded.v3',
        service=event_contracts()["events"]["payment.succeeded.v3"]["owner"], tenant_id=tenant, payload=payload.to_envelope_payload())
    return consumer, engine, applied, uuid.uuid4(), envelope


@pytest.mark.asyncio
async def test_ack_after_commit_and_duplicate_does_not_handle_again(monkeypatch):
    consumer, engine, applied, event_id, envelope = delivery(monkeypatch)
    assert await consumer.receive(event_id, envelope) is True
    engine.order.append('ack')
    assert engine.order == ['claim', 'handle', 'commit', 'ack']
    assert await consumer.receive(event_id, envelope) is False
    assert applied.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['handler', 'commit'])
async def test_failed_delivery_stays_pending_for_retry(monkeypatch, failure):
    consumer, engine, applied, event_id, envelope = delivery(monkeypatch)
    if failure == 'handler':
        applied.side_effect = RuntimeError('handler failed')
    else:
        engine.fail_commit = True
    with pytest.raises(RuntimeError, match='failed'):
        await consumer.receive(event_id, envelope)
    assert engine.committed == {}
    applied.side_effect = None
    engine.fail_commit = False
    assert await consumer.receive(event_id, envelope) is True
    assert await consumer.receive(event_id, envelope) is False
    assert applied.await_count == 2


@pytest.mark.asyncio
@pytest.mark.parametrize('block_during_handler', [False, True])
async def test_guard_failure_rolls_back_inbox_and_allows_retry(monkeypatch, block_during_handler):
    blocked = not block_during_handler
    consumer, engine, applied, event_id, envelope = delivery(monkeypatch, blocked=lambda: blocked)
    async def block(*args):
        nonlocal blocked
        blocked = True
    if block_during_handler:
        applied.side_effect = block
    with pytest.raises(RuntimeError, match='guard blocked'):
        await consumer.receive(event_id, envelope)
    assert engine.committed == {}
    assert applied.await_count == int(block_during_handler)
    blocked = False
    applied.side_effect = None
    assert await consumer.receive(event_id, envelope) is True
    assert await consumer.receive(event_id, envelope) is False


def test_no_database_has_no_consumer():
    assert payments.resolve_payment_consumer(store=SimpleNamespace()) is None

