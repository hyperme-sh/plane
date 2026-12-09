"""A live lease fails with the standard refund when its host stops heartbeating."""

from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from host_fixture import FYBER_AGX_DEVICE_ID

from hypermesh_service.domain.models import JobKind, Lease, LeaseKind, LeaseStatus
from hypermesh_service.events import LEASE_FAILED_V1
from hypermesh_service.heartbeat_grace import set_process_started_at
from hypermesh_service.lease_heartbeat_loss import (
    DEFAULT_OFFLINE_GRACE_S,
    REASON_HOST_OFFLINE,
    fail_offline_leases,
    fail_offline_leases_for_tenant,
    offline_grace_s,
    offline_retry_s,
)
from hypermesh_service.fleet_health import DEFAULT_HEARTBEAT_STALE_S
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from hypermesh_service.store import HypermeshStore

LAST_BEAT = datetime(2026, 10, 1, 12, 0, tzinfo=UTC)
WINDOW = timedelta(seconds=DEFAULT_HEARTBEAT_STALE_S)
GRACE = timedelta(seconds=DEFAULT_OFFLINE_GRACE_S)
PAST_GRACE = LAST_BEAT + WINDOW + GRACE + timedelta(seconds=1)
INSIDE_GRACE = LAST_BEAT + WINDOW + GRACE - timedelta(seconds=1)


@pytest.fixture(autouse=True)
def _offline_settings_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "HYPERMESH_LEASE_OFFLINE_GRACE_S",
        "HYPERMESH_LEASE_OFFLINE_RETRY_S",
        "HYPERMESH_LEASE_OFFLINE_SWEEP_INTERVAL_S",
    ):
        monkeypatch.delenv(name, raising=False)


def _plane_started(moment: datetime) -> None:
    set_process_started_at(moment)


class _CountingPayment:
    def __init__(self, *, fail_first: bool = False, delay_s: float = 0.0) -> None:
        self.calls: list[dict[str, object]] = []
        self._fail = fail_first
        self._delay = delay_s

    async def uncharge_undelivered(self, **kwargs: object) -> None:
        self.calls.append(kwargs)
        if self._delay:
            await asyncio.sleep(self._delay)
        if self._fail:
            self._fail = False
            raise RuntimeError("settle unavailable")


def _host_last_seen(store: HypermeshStore, moment: datetime) -> None:
    devices = store.devices_for(MARKETPLACE_TENANT_ID)
    device = devices[FYBER_AGX_DEVICE_ID]
    devices[device.id] = device.model_copy(update={"last_heartbeat_at": moment})


def _lease(
    store: HypermeshStore,
    *,
    status: LeaseStatus = LeaseStatus.ACTIVE,
    activated_at: datetime | None = LAST_BEAT - timedelta(minutes=30),
) -> Lease:
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=status,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id="llama-3.1-8b-q4",
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=LAST_BEAT - timedelta(minutes=31),
        activated_at=activated_at if status is LeaseStatus.ACTIVE else None,
        billing_record_id=uuid.uuid4(),
        gross_cents=2500,
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


def _failed_events(event_sink: list, lease_id: uuid.UUID) -> list[dict]:
    return [
        event
        for event in event_sink
        if event["event_type"] == LEASE_FAILED_V1
        and event["payload"].get("lease_id") == str(lease_id)
    ]


@pytest.mark.asyncio
async def test_host_offline_past_grace_fails_the_lease_and_refunds_once(
    app, http_client, event_sink
):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    payment = _CountingPayment()

    failed = await fail_offline_leases(store, payment, now=PAST_GRACE)
    again = await fail_offline_leases(store, payment, now=PAST_GRACE + timedelta(hours=1))

    assert [row.id for row in failed] == [lease.id]
    assert again == []
    assert len(payment.calls) == 1
    assert payment.calls[0]["billing_record_id"] == lease.billing_record_id
    assert payment.calls[0]["failed_at"] == LAST_BEAT
    revived = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert revived.status is LeaseStatus.FAILED
    assert revived.failed_at == LAST_BEAT
    events = _failed_events(event_sink, lease.id)
    assert len(events) == 1
    assert events[0]["payload"]["reason"] == REASON_HOST_OFFLINE


@pytest.mark.asyncio
async def test_inside_grace_the_lease_is_unchanged(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    payment = _CountingPayment()

    assert await fail_offline_leases(store, payment, now=INSIDE_GRACE) == []

    row = store.leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert row.status is LeaseStatus.ACTIVE
    assert row.failed_at is None
    assert payment.calls == []


@pytest.mark.asyncio
async def test_heartbeat_back_inside_grace_keeps_the_lease(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    payment = _CountingPayment()

    # Stale, still inside grace: nothing happens.
    stale = LAST_BEAT + WINDOW + timedelta(seconds=30)
    assert await fail_offline_leases(store, payment, now=stale) == []
    # The host comes back before the grace period ends.
    _host_last_seen(store, stale)
    assert await fail_offline_leases(store, payment, now=PAST_GRACE) == []

    row = store.leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert row.status is LeaseStatus.ACTIVE
    assert row.failed_at is None
    assert payment.calls == []


@pytest.mark.asyncio
async def test_concurrent_replica_sweeps_fail_and_refund_once(app, http_client, event_sink):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    replicas = [store, HypermeshStore(store._persist), HypermeshStore(store._persist)]
    payment = _CountingPayment(delay_s=0.01)

    results = await asyncio.gather(
        *(fail_offline_leases(replica, payment, now=PAST_GRACE) for replica in replicas)
    )

    assert sum(len(found) for found in results) == 1
    assert len(payment.calls) == 1
    assert len(_failed_events(event_sink, lease.id)) == 1
    revived = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert revived.status is LeaseStatus.FAILED


@pytest.mark.asyncio
async def test_existing_recorded_failure_wins_the_claim(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    other = LAST_BEAT + timedelta(seconds=5)
    assert store.claim_lease_transition(
        MARKETPLACE_TENANT_ID,
        lease.id,
        expect_status=LeaseStatus.ACTIVE,
        failed_at=other,
    )
    payment = _CountingPayment()

    assert await fail_offline_leases(store, payment, now=PAST_GRACE) == []
    assert payment.calls == []
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].failed_at == other


@pytest.mark.asyncio
async def test_unfinished_claim_is_completed_after_the_retry_delay(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    payment = _CountingPayment(fail_first=True)

    # The settle call fails after the claim. The sweep logs and moves on.
    assert await fail_offline_leases(store, payment, now=PAST_GRACE) == []
    row = store.leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert row.status is LeaseStatus.ACTIVE
    assert row.failed_at == LAST_BEAT

    # Inside the retry delay the claim is left to its owner.
    assert await fail_offline_leases(store, payment, now=PAST_GRACE + timedelta(seconds=5)) == []
    assert len(payment.calls) == 1

    later = PAST_GRACE + timedelta(seconds=offline_retry_s() + 1)
    finished = await fail_offline_leases(store, payment, now=later)
    assert [row.id for row in finished] == [lease.id]
    assert [call["failed_at"] for call in payment.calls] == [LAST_BEAT, LAST_BEAT]
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.FAILED


@pytest.mark.asyncio
async def test_starting_lease_on_an_offline_host_fails(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store, status=LeaseStatus.STARTING)
    payment = _CountingPayment()

    failed = await fail_offline_leases_for_tenant(
        store, MARKETPLACE_TENANT_ID, payment, now=PAST_GRACE
    )

    assert [row.id for row in failed] == [lease.id]
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.FAILED
    assert len(payment.calls) == 1


@pytest.mark.asyncio
async def test_paid_lease_waiting_for_a_stale_host_is_left_alone(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store, status=LeaseStatus.PAID)
    payment = _CountingPayment()

    assert await fail_offline_leases(store, payment, now=PAST_GRACE) == []
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.PAID
    assert payment.calls == []


@pytest.mark.asyncio
async def test_failure_time_is_not_before_activation(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    activated = LAST_BEAT + timedelta(seconds=10)
    lease = _lease(store, activated_at=activated)
    payment = _CountingPayment()

    assert await fail_offline_leases(store, payment, now=PAST_GRACE) == []
    failed = await fail_offline_leases(
        store, payment, now=PAST_GRACE + timedelta(seconds=10)
    )

    assert [row.id for row in failed] == [lease.id]
    assert payment.calls[0]["failed_at"] == activated


@pytest.mark.asyncio
async def test_plane_restart_gives_hosts_the_full_window(app, http_client):
    store = app.state.hm_store
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    payment = _CountingPayment()
    # The plane was down; it came back just before the sweep.
    restarted = PAST_GRACE + timedelta(hours=1)
    _plane_started(restarted)

    assert await fail_offline_leases(store, payment, now=restarted + WINDOW) == []
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.ACTIVE

    failed = await fail_offline_leases(
        store, payment, now=restarted + WINDOW + GRACE + timedelta(seconds=1)
    )
    assert [row.id for row in failed] == [lease.id]
    # The renter is not charged for the time after the last heartbeat.
    assert payment.calls[0]["failed_at"] == LAST_BEAT


@pytest.mark.asyncio
async def test_grace_setting_moves_the_deadline(app, http_client, monkeypatch):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    payment = _CountingPayment()
    monkeypatch.setenv("HYPERMESH_LEASE_OFFLINE_GRACE_S", "600")

    assert await fail_offline_leases(store, payment, now=PAST_GRACE) == []
    failed = await fail_offline_leases(
        store, payment, now=LAST_BEAT + WINDOW + timedelta(seconds=601)
    )
    assert [row.id for row in failed] == [lease.id]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, DEFAULT_OFFLINE_GRACE_S),
        ("", DEFAULT_OFFLINE_GRACE_S),
        ("0", 0.0),
        ("45", 45.0),
        ("-1", DEFAULT_OFFLINE_GRACE_S),
        ("soon", DEFAULT_OFFLINE_GRACE_S),
        ("nan", DEFAULT_OFFLINE_GRACE_S),
    ],
)
def test_grace_setting_parses_with_a_safe_default(monkeypatch, raw, expected):
    if raw is None:
        monkeypatch.delenv("HYPERMESH_LEASE_OFFLINE_GRACE_S", raising=False)
    else:
        monkeypatch.setenv("HYPERMESH_LEASE_OFFLINE_GRACE_S", raw)
    assert offline_grace_s() == expected


@pytest.mark.asyncio
async def test_sweep_runs_in_the_service(app, http_client):
    assert app.state.lease_offline_task is not None
    assert not app.state.lease_offline_task.done()


@pytest.mark.asyncio
async def test_claim_is_finished_even_after_the_host_comes_back(app, http_client, event_sink):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    payment = _CountingPayment(fail_first=True)

    assert await fail_offline_leases(store, payment, now=PAST_GRACE) == []
    # The host reconnects after the claim but before the lease was failed.
    _host_last_seen(store, PAST_GRACE + timedelta(seconds=10))
    later = PAST_GRACE + timedelta(seconds=offline_retry_s() + 1)
    finished = await fail_offline_leases(store, payment, now=later)

    assert [row.id for row in finished] == [lease.id]
    assert [call["failed_at"] for call in payment.calls] == [LAST_BEAT, LAST_BEAT]
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.FAILED
    assert len(_failed_events(event_sink, lease.id)) == 1


@pytest.mark.asyncio
async def test_window_completion_on_a_stale_replica_does_not_end_a_claimed_lease(
    app, http_client, monkeypatch
):
    from hypermesh_service import leases as leases_mod

    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    sibling = HypermeshStore(store._persist)
    assert sibling.leases_for(MARKETPLACE_TENANT_ID)[lease.id].failed_at is None
    payment = _CountingPayment()

    assert store.claim_lease_transition(
        MARKETPLACE_TENANT_ID, lease.id, expect_status=LeaseStatus.ACTIVE, failed_at=LAST_BEAT
    )
    monkeypatch.setattr(leases_mod, "still_green_for_lease", lambda *_: True)
    result = await leases_mod.complete_green_window(
        sibling, MARKETPLACE_TENANT_ID, lease.id, payment=payment
    )

    assert result.status is LeaseStatus.ACTIVE
    assert result.failed_at == LAST_BEAT
    assert payment.calls == []


@pytest.mark.asyncio
async def test_renter_close_on_a_stale_replica_does_not_refund_over_a_claim(app, http_client):
    from hypermesh_service.leases import cancel_renter_lease

    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    sibling = HypermeshStore(store._persist)
    assert sibling.leases_for(MARKETPLACE_TENANT_ID)[lease.id].failed_at is None
    assert store.claim_lease_transition(
        MARKETPLACE_TENANT_ID, lease.id, expect_status=LeaseStatus.ACTIVE, failed_at=LAST_BEAT
    )

    payment = _CountingPayment()
    result = await cancel_renter_lease(sibling, MARKETPLACE_TENANT_ID, lease.id, payment=payment)

    assert result.status is LeaseStatus.ACTIVE
    # The renter's settlement is never sent, so the failure settles the row.
    assert payment.calls == []


@pytest.mark.asyncio
async def test_ended_lease_is_not_claimed(app, http_client):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    sibling = HypermeshStore(store._persist)
    assert store.claim_lease_transition(
        MARKETPLACE_TENANT_ID, lease.id, expect_status=LeaseStatus.ACTIVE, status=LeaseStatus.ENDED
    )
    payment = _CountingPayment()

    assert await fail_offline_leases(sibling, payment, now=PAST_GRACE) == []
    assert payment.calls == []
    revived = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert revived.status is LeaseStatus.ENDED
    assert revived.failed_at is None


def test_infinite_settings_fall_back_to_the_default(monkeypatch):
    monkeypatch.setenv("HYPERMESH_LEASE_OFFLINE_GRACE_S", "inf")
    monkeypatch.setenv("HYPERMESH_LEASE_OFFLINE_RETRY_S", "Infinity")
    assert offline_grace_s() == DEFAULT_OFFLINE_GRACE_S
    assert offline_retry_s() == 120.0


@pytest.mark.asyncio
async def test_concurrent_retries_of_an_unfinished_claim_fail_once(app, http_client, event_sink):
    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    first = _CountingPayment(fail_first=True)
    assert await fail_offline_leases(store, first, now=PAST_GRACE) == []

    replicas = [store, HypermeshStore(store._persist), HypermeshStore(store._persist)]
    payment = _CountingPayment(delay_s=0.01)
    later = PAST_GRACE + timedelta(seconds=offline_retry_s() + 1)
    results = await asyncio.gather(
        *(fail_offline_leases(replica, payment, now=later) for replica in replicas)
    )

    assert sum(len(found) for found in results) == 1
    assert len(payment.calls) == 1
    assert len(_failed_events(event_sink, lease.id)) == 1


@pytest.mark.asyncio
async def test_sweep_walks_persisted_tenants_not_request_keys(app, http_client):
    from hypermesh_service.lease_heartbeat_loss import _tenants

    store = app.state.hm_store
    stray = uuid.uuid4()
    store.devices_for(stray)
    store.leases_for(stray)

    assert stray in store.devices
    assert stray not in _tenants(store)


@pytest.mark.asyncio
async def test_close_keeps_its_claim_when_settlement_fails(app, http_client):
    from hypermesh_service.leases import cancel_renter_lease

    store = app.state.hm_store
    lease = _lease(store, activated_at=datetime.now(UTC) - timedelta(minutes=10))
    payment = _CountingPayment(fail_first=True)

    with pytest.raises(RuntimeError, match="settle unavailable"):
        await cancel_renter_lease(store, MARKETPLACE_TENANT_ID, lease.id, payment=payment)
    held = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert held.status is LeaseStatus.REFUNDED
    assert held.ended_at is None
    assert held.failed_at is None

    closed = await cancel_renter_lease(store, MARKETPLACE_TENANT_ID, lease.id, payment=payment)
    assert closed.status is LeaseStatus.REFUNDED
    assert closed.ended_at is not None
    assert len(payment.calls) == 2


class _AmbiguousPayment:
    """Commits the first settlement, then the response is lost."""

    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self._lost = True

    async def uncharge_undelivered(self, **kwargs: object) -> None:
        self.calls.append(kwargs)
        if self._lost:
            self._lost = False
            raise httpx.ReadTimeout("response lost")


@pytest.mark.asyncio
async def test_renter_close_keeps_the_claim_after_an_ambiguous_failure(app, http_client):
    from hypermesh_service.leases import cancel_renter_lease

    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store, activated_at=datetime.now(UTC) - timedelta(minutes=10))
    payment = _AmbiguousPayment()

    with pytest.raises(httpx.ReadTimeout):
        await cancel_renter_lease(store, MARKETPLACE_TENANT_ID, lease.id, payment=payment)
    held = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert held.status is LeaseStatus.REFUNDED
    assert held.ended_at is None

    # The host-failure sweep cannot take a lease the renter close holds.
    sweep_payment = _CountingPayment()
    assert await fail_offline_leases(store, sweep_payment, now=PAST_GRACE) == []
    assert sweep_payment.calls == []

    assert held.close_requested_at is not None
    # The claim frees the device, so access ends before settlement starts.
    assert lease.id in store.revoked_tickets_for(MARKETPLACE_TENANT_ID)
    assert any(
        job.kind is JobKind.LEASE_STOP and job.lease_id == lease.id
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
    )

    # A repeat close, here on another replica, retries the same settlement.
    sibling = HypermeshStore(store._persist)
    closed = await cancel_renter_lease(sibling, MARKETPLACE_TENANT_ID, lease.id, payment=payment)
    assert closed.status is LeaseStatus.REFUNDED
    assert closed.ended_at is not None
    # Same close time, so the retry sends the amounts already settled.
    assert payment.calls[1] == payment.calls[0]
    assert closed.gross_cents == payment.calls[0]["delivered_cents"]
    assert len(payment.calls) == 2
    again = await cancel_renter_lease(sibling, MARKETPLACE_TENANT_ID, lease.id, payment=payment)
    assert again.ended_at == closed.ended_at
    assert len(payment.calls) == 2


class _RevocationCheckingPayment:
    """Records whether access was already revoked when settlement started."""

    def __init__(self, store: HypermeshStore) -> None:
        self._store = store
        self.revoked_before_settle: bool | None = None

    async def uncharge_undelivered(self, **kwargs: object) -> None:
        lease_id = next(
            lease.id
            for lease in self._store.leases_for(MARKETPLACE_TENANT_ID).values()
            if lease.billing_record_id == kwargs["billing_record_id"]
        )
        self.revoked_before_settle = lease_id in self._store.revoked_tickets_for(
            MARKETPLACE_TENANT_ID
        ) and any(
            job.kind is JobKind.LEASE_STOP and job.lease_id == lease_id
            for job in self._store.jobs_for(MARKETPLACE_TENANT_ID).values()
        )


@pytest.mark.asyncio
async def test_close_revokes_access_before_calling_payment_service(app, http_client):
    from hypermesh_service.leases import cancel_renter_lease

    store = app.state.hm_store
    lease = _lease(store, activated_at=datetime.now(UTC) - timedelta(minutes=10))
    payment = _RevocationCheckingPayment(store)

    await cancel_renter_lease(store, MARKETPLACE_TENANT_ID, lease.id, payment=payment)

    assert payment.revoked_before_settle is True


@pytest.mark.asyncio
async def test_close_finish_writes_the_charged_amount_with_ended_at(app, http_client):
    store = app.state.hm_store
    lease = _lease(store)
    stamp = datetime.now(UTC)
    assert store.claim_lease_transition(
        MARKETPLACE_TENANT_ID,
        lease.id,
        expect_status=LeaseStatus.ACTIVE,
        status=LeaseStatus.REFUNDED,
        close_requested_at=stamp,
    )
    assert store.claim_lease_transition(
        MARKETPLACE_TENANT_ID,
        lease.id,
        expect_status=LeaseStatus.REFUNDED,
        ended_at=stamp,
        gross_cents=417,
    )
    # A crash right after the finish still leaves the charged amount durable.
    durable = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert durable.ended_at == stamp
    assert durable.gross_cents == 417


@pytest.mark.asyncio
async def test_sweep_uses_persistence_without_an_outgoing_publisher(
    monkeypatch, payment_client, contract_client, program_client
):
    from asgi_lifespan import LifespanManager
    from controlplane_api import config as api_config

    import hypermesh_service.app as app_module
    import hypermesh_service.lease_heartbeat_loss as loss_module

    monkeypatch.setattr(api_config.settings, "database_url", "postgresql+asyncpg://x:x@localhost:1/x")
    monkeypatch.delenv("HYPERMESH_PAYMENT_PROVIDER_URL", raising=False)
    order: list[str] = []

    async def fake_loop(*_args: object, blocked=None) -> None:
        assert callable(blocked) and not blocked()
        order.append("sweep started")

    monkeypatch.setattr(app_module, "resolve_payment_consumer", lambda **_kwargs: None)
    monkeypatch.setattr(loss_module, "run_lease_offline_loop", fake_loop)

    app = app_module.create_app(
        enable_db_middleware=False,
        payment_client=payment_client,
        contract_client=contract_client,
        program_client=program_client,
    )
    async with LifespanManager(app):
        await asyncio.sleep(0)
        assert app.state.lease_offline_task is not None
        await app.state.lease_offline_task

    assert order == ["sweep started"]


@pytest.mark.asyncio
async def test_concurrent_retries_of_an_ambiguous_close_finish_once(app, http_client, event_sink):
    from hypermesh_service.events import PAYOUT_DUE_V1
    from hypermesh_service.leases import cancel_renter_lease

    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store, activated_at=datetime.now(UTC) - timedelta(minutes=10))
    with pytest.raises(httpx.ReadTimeout):
        await cancel_renter_lease(
            store, MARKETPLACE_TENANT_ID, lease.id, payment=_AmbiguousPayment()
        )

    replicas = [HypermeshStore(store._persist) for _ in range(3)]
    payment = _CountingPayment(delay_s=0.01)
    results = await asyncio.gather(
        *(
            cancel_renter_lease(replica, MARKETPLACE_TENANT_ID, lease.id, payment=payment)
            for replica in replicas
        )
    )

    assert {result.status for result in results} == {LeaseStatus.REFUNDED}
    payouts = [
        event
        for event in event_sink
        if event["event_type"] == PAYOUT_DUE_V1
        and event["payload"].get("lease_id") == str(lease.id)
    ]
    assert len(payouts) == 0
    audits = [
        row
        for row in HypermeshStore(store._persist).lease_audit_for(MARKETPLACE_TENANT_ID).values()
        if row.lease_id == lease.id and row.reason == "renter_cancelled"
    ]
    assert len(audits) == 1


@pytest.mark.asyncio
async def test_close_on_a_stale_replica_finishes_an_unsettled_claim(app, http_client):
    from hypermesh_service.leases import cancel_renter_lease

    store = app.state.hm_store
    lease = _lease(store, activated_at=datetime.now(UTC) - timedelta(minutes=10))
    stale = HypermeshStore(store._persist)
    assert stale.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.ACTIVE
    with pytest.raises(RuntimeError, match="settle unavailable"):
        await cancel_renter_lease(
            store, MARKETPLACE_TENANT_ID, lease.id, payment=_CountingPayment(fail_first=True)
        )
    stale.leases[MARKETPLACE_TENANT_ID][lease.id] = lease

    payment = _CountingPayment()
    closed = await cancel_renter_lease(stale, MARKETPLACE_TENANT_ID, lease.id, payment=payment)

    assert closed.ended_at is not None
    assert len(payment.calls) == 1
    held = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert held.close_requested_at is not None
    assert payment.calls[0]["delivered_cents"] == closed.gross_cents


@pytest.mark.asyncio
async def test_stale_replica_failure_keeps_the_sweeps_heartbeat_time(app, http_client, event_sink):
    from hypermesh_service.leases import fail_lease

    store = app.state.hm_store
    _plane_started(LAST_BEAT - timedelta(days=1))
    _host_last_seen(store, LAST_BEAT)
    lease = _lease(store)
    stale = HypermeshStore(store._persist)
    assert stale.leases_for(MARKETPLACE_TENANT_ID)[lease.id].failed_at is None

    payment = _CountingPayment(delay_s=0.05)
    sweep = asyncio.create_task(fail_offline_leases(store, payment, now=PAST_GRACE))
    while not payment.calls:
        await asyncio.sleep(0.001)
    # The sweep has recorded the last-heartbeat time and is settling. A
    # failed job result arrives on a replica holding the pre-claim row.
    raced = await fail_lease(
        stale, MARKETPLACE_TENANT_ID, lease.id, reason="cert failed", payment=payment
    )
    await sweep

    assert raced.failed_at == LAST_BEAT
    durable = HypermeshStore(store._persist).leases_for(MARKETPLACE_TENANT_ID)[lease.id]
    assert durable.status is LeaseStatus.FAILED
    assert durable.failed_at == LAST_BEAT
    assert len(payment.calls) == 1
    assert payment.calls[0]["failed_at"] == LAST_BEAT
    assert len(_failed_events(event_sink, lease.id)) == 1


@pytest.mark.asyncio
async def test_failure_on_a_replica_with_only_a_stale_status_still_fails(app, http_client):
    from hypermesh_service.leases import fail_lease

    store = app.state.hm_store
    lease = _lease(store, status=LeaseStatus.STARTING)
    stale = HypermeshStore(store._persist)
    assert stale.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.STARTING
    assert store.claim_lease_transition(
        MARKETPLACE_TENANT_ID, lease.id, expect_status=LeaseStatus.STARTING, status=LeaseStatus.ACTIVE
    )
    payment = _CountingPayment()
    stamp = datetime.now(UTC)

    failed = await fail_lease(
        stale, MARKETPLACE_TENANT_ID, lease.id, reason="cert failed", payment=payment, failed_at=stamp
    )

    assert failed.status is LeaseStatus.FAILED
    assert failed.failed_at == stamp
    assert len(payment.calls) == 1
