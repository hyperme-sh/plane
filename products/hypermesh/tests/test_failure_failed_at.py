from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Host-failure settle carries the detection time, including on retry."""


import uuid
from datetime import UTC, datetime, timedelta

import pytest

from hypermesh_service.domain.models import (
    CertJob,
    JobKind,
    JobStatus,
    Lease,
    LeaseKind,
    LeaseStatus,
    LoadedInstanceState,
    PathBState,
)
from hypermesh_service.leases import (
    apply_job_result,
    cancel_renter_lease,
    complete_green_window,
    fail_lease,
    still_green_for_lease,
)
from hypermesh_service.payment_client import HttpPaymentClient
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore

TRIPPED = datetime(2026, 9, 25, 12, 30, tzinfo=UTC)
LATER = TRIPPED + timedelta(minutes=20)


class _Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return TRIPPED


class _FlakyPayment:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []
        self._fail = True

    async def uncharge_undelivered(self, **kwargs: object) -> None:
        self.calls.append(kwargs)
        if self._fail:
            self._fail = False
            raise RuntimeError("settle unavailable")


def _active_lease(tenant_id: uuid.UUID, billing_record_id: uuid.UUID) -> Lease:
    return Lease(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.UUID("11111111-1111-1111-1111-111111111111"),
        class_id="agx-large",
        catalog_id="llama-3.1-8b-q4",
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=TRIPPED - timedelta(minutes=30),
        activated_at=TRIPPED - timedelta(minutes=30),
        billing_record_id=billing_record_id,
        gross_cents=2500,
    )


def _job(tenant_id: uuid.UUID, kind: JobKind, *, lease_id: uuid.UUID | None) -> CertJob:
    return CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant_id,
        device_id=FYBER_AGX_DEVICE_ID,
        kind=kind,
        lease_id=lease_id,
        status=JobStatus.PENDING,
        created_at=TRIPPED - timedelta(minutes=1),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    [JobKind.INSTANCE_CHECK, JobKind.PATH_B, JobKind.COMPACT_CERT],
)
async def test_failed_at_propagates_from_detection_to_settle(
    app, http_client, tenant_a, payment_client, monkeypatch, kind
):
    monkeypatch.setattr("hypermesh_service.leases.datetime", _Clock)
    store = app.state.hm_store
    device = store.devices_for(tenant_a)[FYBER_AGX_DEVICE_ID]
    store.devices_for(tenant_a)[device.id] = device.model_copy(
        update={
            "path_b_state": PathBState.GREEN,
            "loaded_instance_state": LoadedInstanceState.GREEN,
        }
    )
    billing_record_id = uuid.uuid4()
    lease = _active_lease(tenant_a, billing_record_id)
    store.leases_for(tenant_a)[lease.id] = lease
    # Older certification rows may already carry a commitment to settle.
    # Instance checks still detect failure on the current live lease.
    job = _job(tenant_a, kind, lease_id=None if kind is JobKind.INSTANCE_CHECK else lease.id)
    store.jobs_for(tenant_a)[job.id] = job
    payment_client.uncharges.clear()

    await apply_job_result(
        store,
        tenant_a,
        job,
        passed=False,
        image_hash=None,
        payment=payment_client,
    )

    assert payment_client.uncharges[-1]["failed_at"] == TRIPPED
    assert payment_client.uncharges[-1]["billing_record_id"] == billing_record_id
    assert store.leases_for(tenant_a)[lease.id].failed_at == TRIPPED
    revived = HypermeshStore(store._persist)
    assert revived.leases_for(tenant_a)[lease.id].failed_at == TRIPPED


@pytest.mark.asyncio
async def test_settle_retry_reuses_the_original_failed_at(app, http_client, tenant_a):
    store = app.state.hm_store
    device = store.devices_for(tenant_a)[FYBER_AGX_DEVICE_ID]
    store.devices_for(tenant_a)[device.id] = device.model_copy(
        update={
            "path_b_state": PathBState.GREEN,
            "loaded_instance_state": LoadedInstanceState.GREEN,
        }
    )
    lease = _active_lease(tenant_a, uuid.uuid4())
    store.leases_for(tenant_a)[lease.id] = lease
    payment = _FlakyPayment()

    with pytest.raises(RuntimeError, match="settle unavailable"):
        await fail_lease(
            store,
            tenant_a,
            lease.id,
            reason="instance_check_failed",
            payment=payment,
            failed_at=TRIPPED,
        )
    await fail_lease(
        store,
        tenant_a,
        lease.id,
        reason="instance_check_failed",
        payment=payment,
        failed_at=LATER,
    )

    assert [call["failed_at"] for call in payment.calls] == [TRIPPED, TRIPPED]
    revived = HypermeshStore(store._persist)
    assert revived.leases_for(tenant_a)[lease.id].failed_at == TRIPPED
    assert revived.leases_for(tenant_a)[lease.id].status is LeaseStatus.FAILED


@pytest.mark.asyncio
async def test_http_settle_posts_the_recorded_failed_at(monkeypatch):
    captured: dict[str, object] = {}

    class _Response:
        status_code = 200

        def raise_for_status(self) -> None:
            return None

    class _Client:
        def __init__(self, *args: object, **kwargs: object) -> None:
            del args, kwargs

        async def __aenter__(self) -> _Client:
            return self

        async def __aexit__(self, *args: object) -> None:
            return None

        async def post(self, url: str, headers=None, json=None):
            captured["url"] = url
            captured["json"] = json
            return _Response()

    monkeypatch.setattr("hypermesh_service.payment_client.httpx.AsyncClient", _Client)
    billing_record_id = uuid.uuid4()
    await HttpPaymentClient("http://payment.test").uncharge_undelivered(
        tenant_id=MARKETPLACE_TENANT_ID,
        billing_record_id=billing_record_id,
        failed_at=TRIPPED,
    )
    assert captured["url"] == (
        "http://payment.test/api/v1/payments/billing-records/"
        f"{billing_record_id}/undelivered"
    )
    assert captured["json"] == {"failed_at": TRIPPED.isoformat()}


def _green_recovered_device(store, tenant_id):
    device = store.devices_for(tenant_id)[FYBER_AGX_DEVICE_ID]
    store.devices_for(tenant_id)[device.id] = device.model_copy(
        update={
            "path_b_state": PathBState.GREEN,
            "loaded_instance_state": LoadedInstanceState.GREEN,
            "loaded_catalog_id": "llama-3.1-8b-q4",
            "enrolled": True,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("finish", ["complete", "cancel"])
async def test_unsettled_failure_survives_recovery(app, http_client, tenant_a, finish):
    """Settle raised, the box is green again, and a later close still refunds.

    Neither green completion nor a renter close writes the full payout.
    """

    store = app.state.hm_store
    _green_recovered_device(store, tenant_a)
    lease = _active_lease(tenant_a, uuid.uuid4())
    store.leases_for(tenant_a)[lease.id] = lease
    payment = _FlakyPayment()

    with pytest.raises(RuntimeError, match="settle unavailable"):
        await fail_lease(
            store,
            tenant_a,
            lease.id,
            reason="instance_check_failed",
            payment=payment,
            failed_at=TRIPPED,
        )
    parked = store.leases_for(tenant_a)[lease.id]
    assert parked.status is LeaseStatus.ACTIVE
    assert parked.failed_at == TRIPPED
    assert still_green_for_lease(store, parked)

    if finish == "complete":
        done = await complete_green_window(store, tenant_a, lease.id, payment=payment)
    else:
        done = await cancel_renter_lease(store, tenant_a, lease.id, payment=payment)

    assert done.status is LeaseStatus.FAILED
    assert done.failed_at == TRIPPED
    assert [call["failed_at"] for call in payment.calls] == [TRIPPED, TRIPPED]
    assert "delivered_cents" not in payment.calls[-1]


@pytest.mark.parametrize("duration,used,expected", [
    (899, 898, 0),
    (900, 270, 0),
    (900, 271, 301),
    (3600, 0, 0),
    (3600, 4500, 1000),
])
def test_time_based_failure_charge(duration, used, expected):
    from hypermesh_service.domain.lease_pricing import failure_charge

    assert failure_charge(1000, duration, used)[0] == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy", [False, True])
async def test_committed_provider_decline_is_idempotent_and_preserves_host_state(legacy):
    from unittest.mock import AsyncMock
    from hypermesh_service.lease_reconciliation import receive_provider_failures, sweep_once
    from fastapi import HTTPException

    tenant, billing = uuid.uuid4(), uuid.uuid4()
    from hypermesh_service.persist import MemoryPersistSession
    store = HypermeshStore(MemoryPersistSession())
    lease = _active_lease(tenant, billing).model_copy(update={
        "status": LeaseStatus.OFFERED, "activated_at": None, "payment_currency": "usd",
        "creation_intent": {"state": "confirmed"}})
    store.leases_for(tenant)[lease.id] = lease
    answer = {"billing_record_id": str(billing), "currency": "usd", "status": "failed",
              "provider_failures": ["funding_failed"]}
    with pytest.raises(HTTPException):
        receive_provider_failures(store, lease, dict(answer, billing_record_id=str(uuid.uuid4())))
    result = receive_provider_failures(store, lease, answer)
    assert result.status is LeaseStatus.FAILED and result.failed_at is None
    assert receive_provider_failures(store, result, answer) == result
    assert result.creation_intent["state"] == "funding_declined"
    if legacy:
        store.leases_for(tenant)[lease.id] = result.model_copy(update={
            "creation_intent": result.creation_intent | {"state": "aborted"}})
    payment = AsyncMock()
    await sweep_once(store, payment, None)
    payment.uncharge_undelivered.assert_not_awaited()
    assert payment.mock_calls == []
    saved = store.lease_by_id(tenant, lease.id)
    assert saved.status is LeaseStatus.FAILED and not saved.refund_pending
    assert len(store.lease_audit_for(tenant)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("intent", [None, {}, {"state": "confirmed"}])
async def test_failure_receiver_authenticates_and_reads_the_bound_provider(
    app, http_client, tenant_a, payment_client, intent
):
    from conftest import internal_settle_headers

    billing = uuid.uuid4()
    lease = _active_lease(tenant_a, billing).model_copy(update={
        "payment_currency": "usd", "creation_intent": intent})
    app.state.hm_store.leases_for(tenant_a)[lease.id] = lease
    payment_client.owner_records[str(tenant_a), str(lease.id)] = {
        "tenant_id": str(tenant_a), "lease_id": str(lease.id), "billing_record_id": str(billing),
        "amount_cents": lease.gross_cents, "currency": "usd", "status": "succeeded",
        "provider_failures": ["payout_failed"]}
    path = "/api/v1/hypermesh/internal/provider-failures"
    body = {"lease_id": str(lease.id), "billing_record_id": str(billing)}
    assert (await http_client.post(path, json=body)).status_code == 401
    headers = internal_settle_headers(tenant_a)
    for _ in range(2):
        response = await http_client.post(path, json=body, headers=headers)
        assert response.status_code == 200, response.text
        assert response.json() == dict(body, received=["payout_failed"])
    saved = app.state.hm_store.lease_by_id(tenant_a, lease.id)
    assert saved.status is LeaseStatus.ACTIVE
    assert saved.creation_intent == {"state": "confirmed", "provider_failures": ["payout_failed"]}
    wrong = await http_client.post(path, json=dict(body, billing_record_id=str(uuid.uuid4())), headers=headers)
    assert wrong.status_code == 409
