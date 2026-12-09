"""A blocked durability guard must leave background work pending."""
from controlplane_events.contracts import event_contracts
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hypermesh_service import payment_succeeded as payments
from hypermesh_service.enrollment_guard import wait_for_guard




@pytest.mark.asyncio
async def test_http_payment_guard_rejects_completion_after_guard_blocks(monkeypatch):
    blocked = False
    async def handle(*args):
        nonlocal blocked
        blocked = True
    monkeypatch.setattr(payments, "apply_payment_succeeded", handle)
    route = next(iter(payments._payment_routes(SimpleNamespace(), blocked=lambda: blocked).values()))[1]
    with pytest.raises(RuntimeError, match="guard blocked"):
        await route(None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("job", ["fleet", "offline", "safety", "pricing"])
async def test_writing_jobs_pause_and_resume(monkeypatch, job):
    from hypermesh_service import fleet_health, lease_heartbeat_loss, safety_flags, pricing_round

    blocked = True
    stop, ran = asyncio.Event(), asyncio.Event()
    store = SimpleNamespace(devices={})
    loop = asyncio.get_running_loop()
    def write(*_):
        loop.call_soon_threadsafe(ran.set)
        loop.call_soon_threadsafe(stop.set)
    async def async_write(*_):
        write()
    if job == "fleet":
        monkeypatch.setattr(fleet_health, "evaluate_fleet_alerts", write)
        monkeypatch.setattr(fleet_health, "publish_heartbeat_metrics", lambda *_: None)
        coroutine = fleet_health.run_fleet_health_loop(store, stop, blocked=lambda: blocked)
    elif job == "offline":
        monkeypatch.setattr(lease_heartbeat_loss, "fail_offline_leases", async_write)
        coroutine = lease_heartbeat_loss.run_lease_offline_loop(store, None, stop, blocked=lambda: blocked)
    elif job == "safety":
        monkeypatch.setattr(safety_flags, "retention_sweep_interval_s", lambda: 1)
        monkeypatch.setattr(safety_flags, "sweep_expired_flags", write)
        coroutine = safety_flags.run_safety_retention_loop(store, stop, blocked=lambda: blocked)
    else:
        monkeypatch.setattr(pricing_round, "pricing_rounds_enabled", lambda: True)
        monkeypatch.setattr(pricing_round, "run_pricing_rounds", async_write)
        coroutine = pricing_round.run_pricing_round_loop(store, None, stop, blocked=lambda: blocked)
    task = asyncio.create_task(coroutine)
    try:
        await asyncio.sleep(0.02)
        assert not ran.is_set()
        blocked = False
        await asyncio.wait_for(ran.wait(), timeout=5)
    finally:
        stop.set()
        await asyncio.wait_for(task, timeout=5)


@pytest.mark.asyncio
async def test_paused_work_stops_without_guard_recovery():
    stop = asyncio.Event()
    task = asyncio.create_task(wait_for_guard(lambda: True, stop))
    await asyncio.sleep(0)
    stop.set()
    assert await asyncio.wait_for(task, timeout=1) is False




@pytest.mark.asyncio
async def test_http_payment_guard_rolls_back_receipt_and_allows_replay(migrated_postgres, monkeypatch):
    import uuid
    from controlplane_events.envelope import ControlPlaneEventEnvelope
    from controlplane_events.payloads.payment_events import PaymentSucceededPayload
    from sqlalchemy import text

    blocked = True
    applied = AsyncMock()
    monkeypatch.setattr(payments, 'apply_payment_succeeded', applied)
    consumer = payments.build_payment_succeeded_consumer(
        migrated_postgres, SimpleNamespace(), blocked=lambda: blocked)
    tenant, event_id = uuid.uuid4(), uuid.uuid4()
    payload = PaymentSucceededPayload(tenant_id=tenant, billing_record_id=uuid.uuid4(),
        amount_cents=1800, currency='usd', user_id=uuid.uuid4())
    envelope = ControlPlaneEventEnvelope(event_type='payment.succeeded.v3',
        service=event_contracts()["events"]["payment.succeeded.v3"]["owner"], tenant_id=tenant, payload=payload.to_envelope_payload())
    try:
        with pytest.raises(RuntimeError, match='payment remains pending'):
            await consumer.receive(event_id, envelope)
        applied.assert_not_awaited()
        blocked = False
        async def interrupt(*args):
            nonlocal blocked
            blocked = True
        applied.side_effect = interrupt
        with pytest.raises(RuntimeError, match='receipt remains pending'):
            await consumer.receive(event_id, envelope)
        async with consumer.engine.connect() as db:
            assert await db.scalar(text('SELECT count(*) FROM event_inbox WHERE event_id=:id'), {'id': event_id}) == 0
        blocked = False
        applied.side_effect = None
        assert await consumer.receive(event_id, envelope) is True
        assert await consumer.receive(event_id, envelope) is False
        assert applied.await_count == 2
    finally:
        await consumer.stop()
