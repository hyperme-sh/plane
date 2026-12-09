from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""P0-D lease person bind, can_checkout, and internal settle."""


import uuid
from datetime import UTC, datetime

import pytest

from api.infrastructure.persistence.tenant_membership import MARKETPLACE_TENANT_ID
from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt
from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.domain.models import LoadedInstanceState, PathBState, PlaneRole, SellState
from hypermesh_service.internal_auth import INTERNAL_SETTLE_REQUIRED
from hypermesh_service.lease_auth import (
    LEASE_CREATE_CAN_CHECKOUT_REQUIRED,
    LEASE_CREATE_RENTER_MISMATCH,
    LEASE_CREATE_SERVICE_UNBOUND,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B)
from hypermesh_service.service_user_map import bind_service_user, clear_service_user_map
from conftest import DEFAULT_RENTER_SUB, internal_settle_headers, tenant_session_headers


def _ready_agx(app) -> None:
    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "sell_state": SellState.SELLING,
            "last_heartbeat_at": datetime.now(UTC),
            "role": PlaneRole.HOST,
            "loaded_catalog_id": CATALOG_LLAMA_8B,
            "loaded_instance_state": LoadedInstanceState.GREEN,
            "path_b_state": PathBState.GREEN,
            "enrolled": True,
        }
    )


def _lease_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "request_id": str(uuid.uuid4()),
        "kind": "p2_loaded_model",
        "catalog_id": CATALOG_LLAMA_8B,
        "device_id": str(FYBER_AGX_DEVICE_ID),
        "reserved_hours": 1,
        "purpose": "renter",
    }
    body.update(overrides)
    return body


@pytest.fixture(autouse=True)
def _clear_service_map():
    clear_service_user_map()
    yield
    clear_service_user_map()


@pytest.mark.asyncio
async def test_body_renter_user_id_mismatch_rejected(app, http_client, tenant_headers):
    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_body(renter_user_id=str(uuid.uuid4())),
    )
    assert created.status_code == 403
    assert created.json()["detail"] == LEASE_CREATE_RENTER_MISMATCH


@pytest.mark.asyncio
async def test_lease_create_sets_renter_from_token_sub(app, http_client, tenant_headers):
    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["renter_user_id"] == DEFAULT_RENTER_SUB


@pytest.mark.asyncio
async def test_lease_create_requires_can_checkout(app, http_client):
    _ready_agx(app)
    headers = tenant_session_headers(MARKETPLACE_TENANT_ID, extra_roles=["host"])
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=headers,
        json=_lease_body(),
    )
    assert created.status_code == 403
    assert created.json()["detail"] == LEASE_CREATE_CAN_CHECKOUT_REQUIRED


@pytest.mark.asyncio
async def test_internal_payment_succeeded_rejects_browser_jwt(
    app, http_client, tenant_headers
):
    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    denied = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=tenant_headers,
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 2500,
            "currency": "usd",
            "user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert denied.status_code == 401
    assert denied.json()["detail"] == INTERNAL_SETTLE_REQUIRED

    paid = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 2500,
            "currency": "usd",
            "user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "starting"


@pytest.mark.asyncio
async def test_service_key_lease_requires_recorded_user_map(
    app, http_client, tenant_headers
):
    _ready_agx(app)
    key_id = uuid.uuid4()
    token = mint_api_key_session_jwt(
        key_record_id=key_id,
        tenant_id=MARKETPLACE_TENANT_ID,
        scopes=[],
        purpose="service",
    )
    denied = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers={**tenant_headers, "Authorization": f"Bearer {token}"},
        json=_lease_body(),
    )
    assert denied.status_code == 400
    assert denied.json()["detail"] == LEASE_CREATE_SERVICE_UNBOUND

    renter = uuid.uuid4()
    bind_service_user(key_id, renter)
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers={**tenant_headers, "Authorization": f"Bearer {token}"},
        json=_lease_body(),
    )
    assert created.status_code == 201, created.text
    assert created.json()["renter_user_id"] == str(renter)


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", [
    "Gateway has conflicting WireGuard keys",
    "WireGuard address pool exhausted",
    "WireGuard allocation busy; retry",
])
async def test_allocation_failure_leaves_paid_lease_retryable(
    app, http_client, tenant_headers, monkeypatch, reason
):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import LeaseStatus, JobKind
    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body()
    )
    assert created.status_code == 201, created.text
    row = created.json()
    payload = leases.PaymentSucceededPayload(
        tenant_id=MARKETPLACE_TENANT_ID,
        billing_record_id=uuid.UUID(row["billing_record_id"]),
        amount_cents=2500, currency="usd", user_id=DEFAULT_RENTER_SUB,
    )
    store = app.state.hm_store
    original = leases.allocate_tunnel
    def fail(*args, **kwargs):
        raise ValueError(reason)
    monkeypatch.setattr(leases, "allocate_tunnel", fail)
    with pytest.raises(ValueError, match=reason):
        await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    lease_id = uuid.UUID(row["id"])
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease_id].status == LeaseStatus.PAID
    assert not any(j.lease_id == lease_id and j.kind == JobKind.LEASE_START
                   for j in store.jobs_for(MARKETPLACE_TENANT_ID).values())
    monkeypatch.setattr(leases, "allocate_tunnel", original)
    result = await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    assert result.status == LeaseStatus.STARTING
    await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    starts = [j for j in store.jobs_for(MARKETPLACE_TENANT_ID).values()
              if j.lease_id == lease_id and j.kind == JobKind.LEASE_START]
    assert len(starts) == 1


@pytest.mark.asyncio
async def test_payment_for_a_closed_private_revision_is_refunded_not_started(
    app, http_client, tenant_headers, monkeypatch
):
    from fastapi import HTTPException
    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobKind, LeaseStatus
    from hypermesh_service.private_models import renter
    from unittest.mock import AsyncMock

    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body()
    )
    assert created.status_code == 201, created.text
    row = created.json()
    lease_id = uuid.UUID(row["id"])
    store = app.state.hm_store
    stored = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id]
    store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = stored.model_copy(update={"private_model": {"validation_id": str(uuid.uuid4())}})
    payload = leases.PaymentSucceededPayload(
        tenant_id=MARKETPLACE_TENANT_ID,
        billing_record_id=uuid.UUID(row["billing_record_id"]),
        amount_cents=2500, currency="usd", user_id=DEFAULT_RENTER_SUB,
    )
    monkeypatch.setattr(renter, "authorize_lease", AsyncMock(side_effect=HTTPException(409, "Private model closed")))
    reverse = AsyncMock(return_value=True)
    monkeypatch.setattr(app.state.payment_client, "uncharge_undelivered", reverse)
    result = await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    assert result.status == LeaseStatus.REFUNDED
    reverse.assert_awaited_once()
    assert not any(job.lease_id == lease_id and job.kind == JobKind.LEASE_START
                   for job in store.jobs_for(MARKETPLACE_TENANT_ID).values())


@pytest.mark.asyncio
async def test_payment_on_a_host_reserved_for_lab_validation_is_refunded(
    app, http_client, tenant_headers, monkeypatch
):
    from unittest.mock import AsyncMock

    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobKind, LeaseStatus

    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body()
    )
    assert created.status_code == 201, created.text
    row = created.json()
    store = app.state.hm_store
    monkeypatch.setattr(store, "reserved_lab_devices", lambda tenant: {FYBER_AGX_DEVICE_ID})
    reverse = AsyncMock(return_value=True)
    monkeypatch.setattr(app.state.payment_client, "uncharge_undelivered", reverse)
    payload = leases.PaymentSucceededPayload(
        tenant_id=MARKETPLACE_TENANT_ID, billing_record_id=uuid.UUID(row["billing_record_id"]),
        amount_cents=2500, currency="usd", user_id=DEFAULT_RENTER_SUB,
    )
    result = await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    assert result.status == LeaseStatus.REFUNDED
    reverse.assert_awaited_once()
    assert not any(job.kind == JobKind.LEASE_START for job in store.jobs_for(MARKETPLACE_TENANT_ID).values())


@pytest.mark.asyncio
async def test_payment_callback_reuses_a_private_start_queued_elsewhere(
    app, http_client, tenant_headers, monkeypatch
):
    from unittest.mock import AsyncMock

    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobKind
    from hypermesh_service.private_models import renter
    from hypermesh_service.store import HypermeshStore

    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body()
    )
    assert created.status_code == 201, created.text
    row = created.json()
    lease_id = uuid.UUID(row["id"])
    store = app.state.hm_store
    pin = {"validation_id": str(uuid.uuid4()), "target": {
        "revision_id": str(uuid.uuid4()), "file_sha256": "a" * 64, "size_bytes": 10,
        "runtime_image": SEEDED_LLAMA_RUNTIME, "runtime": "nvidia"}}
    pinned = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id].model_copy(update={"private_model": pin})
    store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = pinned
    queued = leases._enqueue_lease_start(HypermeshStore(), pinned)

    async def refresh(callback_store, device):
        callback_store.jobs_for(MARKETPLACE_TENANT_ID)[queued.id] = queued

    monkeypatch.setattr(renter, "refresh_device_jobs", refresh)
    monkeypatch.setattr(renter, "authorize_lease", AsyncMock())
    payload = leases.PaymentSucceededPayload(
        tenant_id=MARKETPLACE_TENANT_ID, billing_record_id=uuid.UUID(row["billing_record_id"]),
        amount_cents=2500, currency="usd", user_id=DEFAULT_RENTER_SUB,
    )
    await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    starts = [job for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
              if job.lease_id == lease_id and job.kind == JobKind.LEASE_START]
    assert [job.id for job in starts] == [queued.id]


@pytest.mark.asyncio
async def test_closure_that_wins_the_paid_to_starting_claim_refunds_the_payment(
    app, http_client, tenant_headers, monkeypatch
):
    from unittest.mock import AsyncMock

    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobKind, LeaseStatus
    from hypermesh_service.private_models import renter

    _ready_agx(app)
    created = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body()
    )
    assert created.status_code == 201, created.text
    row = created.json()
    lease_id = uuid.UUID(row["id"])
    store = app.state.hm_store
    pin = {"validation_id": str(uuid.uuid4()), "target": {
        "revision_id": str(uuid.uuid4()), "file_sha256": "a" * 64, "size_bytes": 10,
        "runtime_image": SEEDED_LLAMA_RUNTIME, "runtime": "nvidia"}}
    store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id].model_copy(
        update={"private_model": pin})

    async def authorize_then_close(*args, **kwargs):
        # Closure commits after the authorization read and before the claim.
        store.revoked_tickets_for(MARKETPLACE_TENANT_ID).add(lease_id)

    monkeypatch.setattr(renter, "authorize_lease", authorize_then_close)
    reverse = AsyncMock(return_value=True)
    monkeypatch.setattr(app.state.payment_client, "uncharge_undelivered", reverse)
    payload = leases.PaymentSucceededPayload(
        tenant_id=MARKETPLACE_TENANT_ID, billing_record_id=uuid.UUID(row["billing_record_id"]),
        amount_cents=2500, currency="usd", user_id=DEFAULT_RENTER_SUB,
    )
    result = await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    assert result.status == LeaseStatus.REFUNDED
    reverse.assert_awaited_once()
    assert not any(job.lease_id == lease_id and job.kind == JobKind.LEASE_START
                   for job in store.jobs_for(MARKETPLACE_TENANT_ID).values())


class _ObservedPayment:
    """Fake payment client that records whether the host was claimed during the call."""

    def __init__(self, store, fail: bool = False) -> None:
        from hypermesh_service.payment_client import FakePaymentClient

        self.inner, self.store, self.fail, self.calls = FakePaymentClient(), store, fail, 0
        self.claimed_during_call = None

    def __getattr__(self, name):
        return getattr(self.inner, name)

    async def create_lease_payment(self, **kwargs):
        self.calls += 1
        self.claimed_during_call = [
            lease for lease in self.store.leases_for(MARKETPLACE_TENANT_ID).values()
            if lease.device_id == FYBER_AGX_DEVICE_ID and lease.billing_record_id is None
        ]
        if self.fail:
            raise RuntimeError("payment unavailable")
        return await self.inner.create_lease_payment(**kwargs)


async def _offer(http_client, tenant_headers):
    return await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body())


def _leases_on_agx(store):
    return [lease for lease in store.leases_for(MARKETPLACE_TENANT_ID).values() if lease.device_id == FYBER_AGX_DEVICE_ID]


@pytest.mark.asyncio
async def test_host_is_claimed_before_payment_and_claim_converts_on_success(app, http_client, tenant_headers):
    _ready_agx(app)
    store = app.state.hm_store
    app.state.payment_client = observed = _ObservedPayment(store)
    created = await _offer(http_client, tenant_headers)
    assert created.status_code == 201, created.text
    assert len(observed.claimed_during_call) == 1
    assert observed.claimed_during_call[0].id == uuid.UUID(created.json()["id"])
    (lease,) = _leases_on_agx(store)
    assert lease.billing_record_id is not None and lease.status.value == "offered"


@pytest.mark.asyncio
async def test_failed_payment_preserves_the_pending_intent(app, http_client, tenant_headers):
    _ready_agx(app)
    store = app.state.hm_store
    app.state.payment_client = observed = _ObservedPayment(store, fail=True)
    created = await _offer(http_client, tenant_headers)
    assert created.status_code >= 400 and observed.calls == 1
    assert len(observed.claimed_during_call) == 1
    assert len(_leases_on_agx(store)) == 1
    assert _leases_on_agx(store)[0].creation_intent["state"] == "pending"


@pytest.mark.asyncio
async def test_failed_contract_call_preserves_the_pending_intent(app, http_client, tenant_headers, monkeypatch):
    from hypermesh_service.contract_client import FakeContractClient

    _ready_agx(app)
    store = app.state.hm_store

    async def refuse(self, **kwargs):
        raise RuntimeError("contract unavailable")

    monkeypatch.setattr(FakeContractClient, "fulfill", refuse)
    created = await _offer(http_client, tenant_headers)
    assert created.status_code >= 400
    assert len(_leases_on_agx(store)) == 1
    assert _leases_on_agx(store)[0].creation_intent["state"] == "pending"


@pytest.mark.asyncio
async def test_reserved_host_is_refused_before_any_remote_call(app, http_client, tenant_headers, monkeypatch):
    _ready_agx(app)
    store = app.state.hm_store
    app.state.payment_client = observed = _ObservedPayment(store)
    monkeypatch.setattr(store, "reserved_lab_devices", lambda tenant: {FYBER_AGX_DEVICE_ID})
    created = await _offer(http_client, tenant_headers)
    assert created.status_code in (404, 409)
    assert observed.calls == 0
    assert _leases_on_agx(store) == []


@pytest.mark.asyncio
async def test_claim_that_expired_during_remote_calls_is_released_when_the_host_was_reserved(
    app, http_client, tenant_headers, monkeypatch
):
    _ready_agx(app)
    store = app.state.hm_store

    class ReservingPayment(_ObservedPayment):
        async def create_lease_payment(self, **kwargs):
            result = await super().create_lease_payment(**kwargs)
            # A validation reserves the host after the claim lapsed.
            monkeypatch.setattr(store._persist, "reserved_lab_devices", lambda tenant: {FYBER_AGX_DEVICE_ID})
            return result

    app.state.payment_client = ReservingPayment(store)
    created = await _offer(http_client, tenant_headers)
    assert created.status_code == 409
    assert _leases_on_agx(store)[0].status.value == "refunded"
    assert _leases_on_agx(store)[0].refund_pending["state"] == "acknowledged"


def test_stale_provisional_claims_are_dropped_on_the_next_offer():
    from datetime import timedelta

    from hypermesh_service import leases
    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
    from hypermesh_service.persist import MemoryPersistSession
    from hypermesh_service.store import new_seeded_store

    store = new_seeded_store(MemoryPersistSession())
    def claim(age):
        return Lease(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, kind=LeaseKind.P1_HARDWARE,
            status=LeaseStatus.OFFERED, renter_user_id=uuid.uuid4(), class_id="agx-large",
            device_id=FYBER_AGX_DEVICE_ID, reserved_hours=1, purpose="renter",
            created_at=datetime.now(UTC) - timedelta(seconds=age))
    stale, fresh = claim(leases.PROVISIONAL_CLAIM_SECONDS + 5), claim(1)
    for lease in (stale, fresh):
        store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    leases._drop_expired_provisional_claims(store, MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID)
    assert set(store.leases_for(MARKETPLACE_TENANT_ID)) >= {fresh.id}
    assert stale.id not in store.leases_for(MARKETPLACE_TENANT_ID)


@pytest.mark.asyncio
async def test_payment_settling_on_a_host_reserved_at_the_paid_claim_is_refunded(
    app, http_client, tenant_headers, monkeypatch
):
    from unittest.mock import AsyncMock

    from hypermesh_service import leases
    from hypermesh_service.domain.models import JobKind, LeaseStatus

    _ready_agx(app)
    created = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body())
    assert created.status_code == 201, created.text
    row = created.json()
    store = app.state.hm_store
    # The reservation commits before the offered -> paid claim runs.
    monkeypatch.setattr(store._persist, "reserved_lab_devices", lambda tenant: {FYBER_AGX_DEVICE_ID})
    reverse = AsyncMock(return_value=True)
    monkeypatch.setattr(app.state.payment_client, "uncharge_undelivered", reverse)
    payload = leases.PaymentSucceededPayload(
        tenant_id=MARKETPLACE_TENANT_ID, billing_record_id=uuid.UUID(row["billing_record_id"]),
        amount_cents=2500, currency="usd", user_id=DEFAULT_RENTER_SUB,
    )
    result = await leases.apply_payment_succeeded(store, payload, app.state.payment_client)
    assert result.status == LeaseStatus.REFUNDED
    reverse.assert_awaited_once()
    assert not any(job.kind == JobKind.LEASE_START for job in store.jobs_for(MARKETPLACE_TENANT_ID).values())


@pytest.mark.asyncio
@pytest.mark.parametrize("active_minutes", [0, 10])
async def test_lifecycle_stop_of_a_private_lease_is_settled_not_just_ended(
    app, http_client, tenant_headers, active_minutes
):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hypermesh_service import leases
    from hypermesh_service.domain.models import CertJob, JobKind, LeaseStatus

    _ready_agx(app)
    created = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body())
    assert created.status_code == 201, created.text
    lease_id = uuid.UUID(created.json()["id"])
    store = app.state.hm_store
    pin = {"validation_id": str(uuid.uuid4()), "target": {
        "revision_id": str(uuid.uuid4()), "file_sha256": "a" * 64, "size_bytes": 10,
        "runtime_image": SEEDED_LLAMA_RUNTIME, "runtime": "nvidia"}}
    now = datetime.now(UTC)
    store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id].model_copy(
        update={"private_model": pin, "status": LeaseStatus.ACTIVE if active_minutes else LeaseStatus.PAID,
                "activated_at": now - timedelta(minutes=active_minutes) if active_minutes else None,
                "gross_cents": 2500})
    job = CertJob(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, device_id=FYBER_AGX_DEVICE_ID,
        lease_id=lease_id, kind=JobKind.LEASE_STOP, created_at=now)
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id] = job
    payment = SimpleNamespace(uncharge_undelivered=AsyncMock())
    await leases.apply_job_result(
        store, MARKETPLACE_TENANT_ID, job, passed=True, image_hash=None, payment=payment,
    )
    settled = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id]
    assert settled.status == LeaseStatus.REFUNDED and settled.ended_at is not None
    payment.uncharge_undelivered.assert_awaited_once()
    delivered = payment.uncharge_undelivered.await_args.kwargs["delivered_cents"]
    assert (delivered > 0) == bool(active_minutes) and delivered < 2500


async def test_one_renter_cannot_hold_unlimited_provisional_claims(app, http_client, tenant_headers):
    from hypermesh_service import leases
    from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus

    _ready_agx(app)
    store = app.state.hm_store
    first = await _offer(http_client, tenant_headers)
    assert first.status_code == 201, first.text
    renter = uuid.UUID(first.json()["renter_user_id"])
    for _ in range(leases.PROVISIONAL_CLAIMS_PER_RENTER):
        lease = Lease(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, kind=LeaseKind.P1_HARDWARE,
            status=LeaseStatus.OFFERED, renter_user_id=renter, class_id="agx-large",
            reserved_hours=1, purpose="renter", created_at=datetime.now(UTC))
        store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    refused = await _offer(http_client, tenant_headers)
    assert refused.status_code == 429
    assert len(_leases_on_agx(store)) == 1


@pytest.mark.asyncio
async def test_failed_settlement_of_a_passed_private_stop_is_replayed_by_a_duplicate_result(
    app, http_client, tenant_headers
):
    from datetime import timedelta
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from hypermesh_service import leases
    from hypermesh_service.domain.models import CertJob, JobKind, LeaseStatus

    _ready_agx(app)
    created = await http_client.post("/api/v1/hypermesh/leases", headers=tenant_headers, json=_lease_body())
    assert created.status_code == 201, created.text
    lease_id = uuid.UUID(created.json()["id"])
    store = app.state.hm_store
    pin = {"validation_id": str(uuid.uuid4()), "target": {
        "revision_id": str(uuid.uuid4()), "file_sha256": "a" * 64, "size_bytes": 10,
        "runtime_image": SEEDED_LLAMA_RUNTIME, "runtime": "nvidia"}}
    now = datetime.now(UTC)
    store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id].model_copy(
        update={"private_model": pin, "status": LeaseStatus.ACTIVE,
                "activated_at": now - timedelta(minutes=10), "gross_cents": 2500})
    job = CertJob(id=uuid.uuid4(), tenant_id=MARKETPLACE_TENANT_ID, device_id=FYBER_AGX_DEVICE_ID,
        lease_id=lease_id, kind=JobKind.LEASE_STOP, created_at=now)
    store.jobs_for(MARKETPLACE_TENANT_ID)[job.id] = job
    failing = SimpleNamespace(uncharge_undelivered=AsyncMock(side_effect=RuntimeError("payment unavailable")))
    with pytest.raises(RuntimeError):
        await leases.apply_job_result(
            store, MARKETPLACE_TENANT_ID, job, passed=True, image_hash=None, payment=failing,
        )
    stuck = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id]
    assert stuck.status == LeaseStatus.REFUNDED and stuck.ended_at is None
    working = SimpleNamespace(uncharge_undelivered=AsyncMock())
    await leases.replay_private_stop_settlement(store, MARKETPLACE_TENANT_ID, lease_id, payment=working)
    settled = store.leases_for(MARKETPLACE_TENANT_ID)[lease_id]
    assert settled.status == LeaseStatus.REFUNDED and settled.ended_at is not None
    working.uncharge_undelivered.assert_awaited_once()
    # A second replay finds it settled and does nothing.
    await leases.replay_private_stop_settlement(store, MARKETPLACE_TENANT_ID, lease_id, payment=working)
    working.uncharge_undelivered.assert_awaited_once()
