from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_HOST_ORG_ID, FYBER_USDC_PUBKEY

"""POST /leases/{id}/close refunds unused time. It is not a fleet failure."""


import uuid
from datetime import UTC, datetime, timedelta

import pytest

from conftest import DEFAULT_RENTER_SUB, internal_settle_headers, tenant_session_headers
from hypermesh_service.domain.models import Lease, LeaseKind, LeaseStatus
from hypermesh_service.domain.money import configured_take_bps, host_net_cents
from hypermesh_service.events import LEASE_ENDED_V1, LEASE_FAILED_V1, PAYOUT_DUE_V1
from hypermesh_service.leases import delivered_gross_cents, export_lease_audit


def _active_lease(
    tenant_id: uuid.UUID,
    lease_id: uuid.UUID,
    *,
    billing_record_id: uuid.UUID | None,
    gross_cents: int | None,
    reserved_hours: int = 1,
    activated_at: datetime | None = None,
    host_org_id: uuid.UUID | None = None,
) -> Lease:
    return Lease(
        id=lease_id,
        tenant_id=tenant_id,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.UUID(DEFAULT_RENTER_SUB),
        class_id="",
        catalog_id="llama-3.1-8b-q4",
        device_id=FYBER_AGX_DEVICE_ID,
        host_org_id=host_org_id,
        reserved_hours=reserved_hours,
        created_at=datetime.now(UTC),
        activated_at=activated_at if activated_at is not None else datetime.now(UTC),
        billing_record_id=billing_record_id,
        gross_cents=gross_cents,
    )


@pytest.mark.asyncio
async def test_close_active_paid_lease_refunds_and_skips_payout(
    http_client, app, tenant_headers, tenant_a, payment_client, event_sink
):
    lease_id = uuid.uuid4()
    billing_record_id = uuid.uuid4()
    app.state.hm_store.leases_for(tenant_a)[lease_id] = _active_lease(
        tenant_a,
        lease_id,
        billing_record_id=billing_record_id,
        gross_cents=1200,
    )

    first = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease_id}/close",
        headers=internal_settle_headers(tenant_a),
    )
    assert first.status_code == 200, first.text
    assert first.json()["status"] == "refunded"
    assert first.json()["gross_cents"] == 0
    assert "path_b" not in first.text

    assert payment_client.uncharges == [
        {
            "tenant_id": tenant_a,
            "billing_record_id": billing_record_id,
            "delivered_cents": 0,
            "reserved_cents": 1200,
            "charged_cents": 0,
            "refund_cents": 1200,
        }
    ]
    event_types = [event["event_type"] for event in event_sink]
    assert LEASE_FAILED_V1 not in event_types
    assert LEASE_ENDED_V1 not in event_types
    assert PAYOUT_DUE_V1 not in event_types
    rows = export_lease_audit(app.state.hm_store, tenant_a, lease_id)
    assert rows[-1]["status"] == "refunded"
    assert rows[-1]["reason"] == "renter_cancelled"

    second = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease_id}/close",
        headers=internal_settle_headers(tenant_a),
    )
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "refunded"
    assert second.json()["id"] == str(lease_id)
    assert len(payment_client.uncharges) == 1


@pytest.mark.asyncio
async def test_close_active_lease_without_billing_refunds_without_uncharge(
    http_client, app, tenant_headers, tenant_a, payment_client, event_sink
):
    lease_id = uuid.uuid4()
    app.state.hm_store.leases_for(tenant_a)[lease_id] = _active_lease(
        tenant_a,
        lease_id,
        billing_record_id=None,
        gross_cents=None,
    )

    response = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease_id}/close",
        headers=internal_settle_headers(tenant_a),
    )
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "refunded"
    assert payment_client.uncharges == []
    assert LEASE_FAILED_V1 not in [event["event_type"] for event in event_sink]


@pytest.mark.asyncio
async def test_close_active_lease_partway_charges_delivered_and_pays_host(
    http_client, app, tenant_headers, tenant_a, payment_client, event_sink, monkeypatch
):
    """Half a reserved hour stays charged. The host is owed that portion only."""

    lease_id = uuid.uuid4()
    billing_record_id = uuid.uuid4()
    started = datetime.now(UTC) - timedelta(minutes=30, seconds=30)
    gross = 1200
    planted = _active_lease(
        tenant_a,
        lease_id,
        billing_record_id=billing_record_id,
        gross_cents=gross,
        reserved_hours=1,
        activated_at=started,
        host_org_id=FYBER_HOST_ORG_ID,
    )
    app.state.hm_store.leases_for(tenant_a)[lease_id] = planted
    before = datetime.now(UTC)

    response = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease_id}/close",
        headers=internal_settle_headers(tenant_a),
    )
    after = datetime.now(UTC)
    assert response.status_code == 200, response.text
    body = response.json()
    low = delivered_gross_cents(planted, now=before)
    high = delivered_gross_cents(planted, now=after)
    assert low == high == 600
    assert body["status"] == "refunded"
    assert body["gross_cents"] == 600

    assert payment_client.uncharges == [
        {
            "tenant_id": tenant_a,
            "billing_record_id": billing_record_id,
            "delivered_cents": 600,
            "reserved_cents": gross,
            "charged_cents": 600,
            "refund_cents": 600,
        }
    ]
    # Delivered facts remain on the lease; payment owns host-share arithmetic.
    assert app.state.hm_store.leases_for(tenant_a)[lease_id].gross_cents == 600
    event_types = [event["event_type"] for event in event_sink]
    assert LEASE_FAILED_V1 not in event_types
    assert LEASE_ENDED_V1 not in event_types
    assert event_types.count(PAYOUT_DUE_V1) == 0
    rows = export_lease_audit(app.state.hm_store, tenant_a, lease_id)
    assert rows[-1]["status"] == "refunded"
    assert rows[-1]["reason"] == "renter_cancelled"

    second = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease_id}/close",
        headers=internal_settle_headers(tenant_a),
    )
    assert second.status_code == 200, second.text
    assert second.json()["status"] == "refunded"
    assert second.json()["gross_cents"] == 600
    assert len(payment_client.uncharges) == 1
    assert [event["event_type"] for event in event_sink].count(PAYOUT_DUE_V1) == 0


async def test_successful_stop_terminalizes_suspended_lease(
    http_client, app, tenant_a, payment_client
):
    from hypermesh_service.domain.models import CertJob, JobKind
    from hypermesh_service.leases import apply_job_result

    store = app.state.hm_store
    lease_id = uuid.uuid4()
    lease = _active_lease(
        tenant_a, lease_id, billing_record_id=None, gross_cents=None
    ).model_copy(update={"status": LeaseStatus.SUSPENDED})
    store.leases_for(tenant_a)[lease_id] = lease
    job = CertJob(
        id=uuid.uuid4(),
        tenant_id=tenant_a,
        device_id=lease.device_id,
        kind=JobKind.LEASE_STOP,
        lease_id=lease_id,
        created_at=datetime.now(UTC),
    )
    store.jobs_for(tenant_a)[job.id] = job
    await apply_job_result(
        store, tenant_a, job, passed=True, image_hash=None, payment=payment_client
    )
    assert store.leases_for(tenant_a)[lease_id].status == LeaseStatus.ENDED


@pytest.mark.asyncio
@pytest.mark.parametrize("lease_status", [LeaseStatus.PAID, LeaseStatus.STARTING, LeaseStatus.ACTIVE])
async def test_renter_cannot_close_reserved_lease(
    http_client, app, tenant_headers, tenant_a, payment_client, event_sink, lease_status
):
    lease_id = uuid.uuid4()
    lease = _active_lease(tenant_a, lease_id, billing_record_id=uuid.uuid4(), gross_cents=1200).model_copy(update={"status": lease_status})
    app.state.hm_store.leases_for(tenant_a)[lease_id] = lease
    before = lease.model_dump()
    response = await http_client.post(f"/api/v1/hypermesh/leases/{lease_id}/close", headers=tenant_headers)
    assert response.status_code == 403
    assert app.state.hm_store.leases_for(tenant_a)[lease_id].model_dump() == before
    assert payment_client.uncharges == []
    assert event_sink == []


@pytest.mark.asyncio
async def test_renter_can_withdraw_unpaid_offer(http_client, app, tenant_headers, tenant_a, payment_client):
    lease_id = uuid.uuid4()
    lease = _active_lease(tenant_a, lease_id, billing_record_id=None, gross_cents=None).model_copy(update={"status": LeaseStatus.OFFERED, "activated_at": None})
    app.state.hm_store.leases_for(tenant_a)[lease_id] = lease
    response = await http_client.post(f"/api/v1/hypermesh/leases/{lease_id}/close", headers=tenant_headers)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "refunded"
    assert payment_client.uncharges == []


@pytest.mark.asyncio
async def test_operator_can_close_another_renters_active_lease(http_client, app, tenant_a, payment_client):
    lease_id = uuid.uuid4()
    lease = _active_lease(tenant_a, lease_id, billing_record_id=uuid.uuid4(), gross_cents=1200, activated_at=datetime.now(UTC)-timedelta(minutes=30), host_org_id=FYBER_HOST_ORG_ID)
    app.state.hm_store.leases_for(tenant_a)[lease_id] = lease
    headers = tenant_session_headers(tenant_a, sub=str(uuid.uuid4()), permissions=["operator:resolve"])
    response = await http_client.post(f"/api/v1/hypermesh/leases/{lease_id}/close", headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["gross_cents"] == 600
    assert payment_client.uncharges[0]["refund_cents"] == 600


@pytest.mark.asyncio
async def test_generic_service_credentials_cannot_close_active_reservation(http_client, app, tenant_a):
    from api.infrastructure.security.api_key_exchange_jwt import mint_api_key_session_jwt

    lease_id = uuid.uuid4()
    app.state.hm_store.leases_for(tenant_a)[lease_id] = _active_lease(tenant_a, lease_id, billing_record_id=None, gross_cents=None)
    token = mint_api_key_session_jwt(key_record_id=uuid.uuid4(), tenant_id=tenant_a, scopes=[], purpose="service")
    response = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease_id}/close",
        headers={"X-Tenant-ID": str(tenant_a), "Authorization": f"Bearer {token}"},
    )
    assert response.status_code in {401, 403}, response.text


@pytest.mark.asyncio
async def test_support_operator_cannot_close_paid_reservation(http_client, app, tenant_a, payment_client):
    lease_id = uuid.uuid4()
    app.state.hm_store.leases_for(tenant_a)[lease_id] = _active_lease(tenant_a, lease_id, billing_record_id=uuid.uuid4(), gross_cents=1200)
    headers = tenant_session_headers(tenant_a, permissions=["operator:support"])
    response = await http_client.post(f"/api/v1/hypermesh/leases/{lease_id}/close", headers=headers)
    assert response.status_code == 403
    assert payment_client.uncharges == []


@pytest.mark.asyncio
async def test_stale_offered_cache_cannot_close_sibling_paid_lease(
    http_client, app, tenant_headers, tenant_a, payment_client, event_sink
):
    from hypermesh_service.store import HypermeshStore

    store = app.state.hm_store
    lease_id = uuid.uuid4()
    offered = _active_lease(tenant_a, lease_id, billing_record_id=uuid.uuid4(), gross_cents=1200).model_copy(
        update={"status": LeaseStatus.OFFERED, "activated_at": None}
    )
    store.leases_for(tenant_a)[lease_id] = offered
    sibling = HypermeshStore(persist=store._persist)
    paid = offered.model_copy(update={"status": LeaseStatus.PAID})
    sibling.leases_for(tenant_a)[lease_id] = paid
    response = await http_client.post(f"/api/v1/hypermesh/leases/{lease_id}/close", headers=tenant_headers)
    assert response.status_code == 403
    assert store.leases_for(tenant_a)[lease_id].status is LeaseStatus.PAID
    assert payment_client.uncharges == []
    assert event_sink == []


@pytest.mark.asyncio
async def test_stale_payment_cannot_resurrect_withdrawn_offer(http_client, app, tenant_a):
    from hypermesh_service.store import HypermeshStore
    from hypermesh_service.leases import apply_payment_succeeded, cancel_renter_lease
    from controlplane_events.payloads.payment_events import PaymentSucceededPayload

    store = app.state.hm_store
    lease_id = uuid.uuid4()
    billing_id = uuid.uuid4()
    offered = _active_lease(tenant_a, lease_id, billing_record_id=billing_id, gross_cents=None).model_copy(
        update={"status": LeaseStatus.OFFERED, "activated_at": None}
    )
    store.leases_for(tenant_a)[lease_id] = offered
    sibling = HypermeshStore(persist=store._persist)
    await cancel_renter_lease(store, tenant_a, lease_id, offered_only=True)
    result = await apply_payment_succeeded(sibling, PaymentSucceededPayload(
        tenant_id=tenant_a, billing_record_id=billing_id, amount_cents=1200,
        currency="usd", user_id=DEFAULT_RENTER_SUB,
    ))
    assert result.status is LeaseStatus.REFUNDED
    assert sibling.leases_for(tenant_a)[lease_id].status is LeaseStatus.REFUNDED


@pytest.mark.asyncio
async def test_completed_private_stop_settles_without_another_stop(http_client, app, tenant_a):
    from hypermesh_service.leases import _settle_renter_close
    store = app.state.hm_store
    lease = _active_lease(tenant_a, uuid.uuid4(), billing_record_id=None, gross_cents=None).model_copy(
        update={"status": LeaseStatus.REFUNDED, "close_requested_at": datetime.now(UTC)})
    store.leases_for(tenant_a)[lease.id] = lease
    await _settle_renter_close(store, tenant_a, lease, payment=None, closed_at=datetime.now(UTC),
                               reason="private_model_closed", stop_completed=True)
    assert not any(job.lease_id == lease.id and str(job.kind) == "lease_stop" for job in store.jobs_for(tenant_a).values())
