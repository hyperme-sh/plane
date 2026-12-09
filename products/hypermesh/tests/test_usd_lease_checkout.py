"""USD owner contracts with memory persistence, scoped auth fixture and fake payment/contract owners."""

from datetime import timedelta
import json
import uuid
import httpx
import pytest
from fastapi import HTTPException
from hypermesh_service import lease_reconciliation as recovery
from hypermesh_service.payment_client import (
    FakePaymentClient,
    HttpPaymentClient,
    PaymentCheckoutError,
    configured_currency,
)
from hypermesh_service.domain.models import LeaseStatus
from hypermesh_service.leases import apply_payment_succeeded
from hypermesh_service.lease_checkout import checkout_window
from controlplane_events.payloads.payment_events import PaymentSucceededPayload
from test_p0d_payment_bind import _ready_agx, _lease_body
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from conftest import DEFAULT_RENTER_SUB


@pytest.fixture
def payment_client():
    return FakePaymentClient(currency="usd", actor_sub=DEFAULT_RENTER_SUB)


@pytest.mark.parametrize(
    "currency,enabled,expected",
    [
        (None, None, "usd"),
        ("usdc", None, None),
        ("usdc", "true", "usdc"),
        ("invalid", "true", None),
    ],
)
def test_currency_default_and_post_v0_guard(monkeypatch, currency, enabled, expected):
    for key, val in [
        ("PAYMENT_LEASE_CURRENCY", currency),
        ("PAYMENT_POST_V0_STABLECOIN_ENABLED", enabled),
    ]:
        monkeypatch.delenv(key, raising=False)
        if val is not None:
            monkeypatch.setenv(key, val)
    if expected is None:
        with pytest.raises(ValueError):
            configured_currency()
    else:
        assert configured_currency() == expected


async def offer(app, http_client, tenant_headers):
    _ready_agx(app)
    body = _lease_body()
    devices = app.state.hm_store.devices_for(MARKETPLACE_TENANT_ID)
    device = devices[uuid.UUID(body["device_id"])]
    devices[device.id] = device.model_copy(update={"usdc_pubkey": None})
    response = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=body
    )
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["status"] == "offered" and result["payment_currency"] == "usd"
    assert result["payment_status"] == "pending"
    assert "checkout_url" not in result
    again = await http_client.post(
        "/api/v1/hypermesh/leases", headers=tenant_headers, json=body
    )
    assert (
        again.status_code == 201
        and again.json()["billing_record_id"] == result["billing_record_id"]
    )
    assert again.json()["payment_status"] == "pending"
    return app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)[uuid.UUID(result["id"])]


async def test_pending_checkout_then_owner_sweep_without_event(
    app, http_client, tenant_headers, monkeypatch
):
    original = app.state.payment_client.payment_status

    async def committed_before_checkout(**kwargs):
        rows = app.state.hm_store._persist.rows["leases"][
            str(kwargs["tenant_id"])
        ].values()
        matched = [
            row
            for row in rows
            if str(row.get("billing_record_id")) == str(kwargs["billing_record_id"])
        ]
        assert (
            len(matched) == 1 and matched[0]["creation_intent"]["state"] == "confirmed"
        )
        return await original(**kwargs)

    monkeypatch.setattr(
        app.state.payment_client, "payment_status", committed_before_checkout
    )
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    assert len(payment.calls) == 1
    assert lease.creation_intent["state"] == "confirmed" and lease.billing_record_id
    owner = payment.owner_records[(str(lease.tenant_id), str(lease.id))]
    owner["status"] = "succeeded"
    await recovery.sweep_once(app.state.hm_store, payment, app.state.contract_client)
    assert (
        app.state.hm_store.leases_for(lease.tenant_id)[lease.id].status
        is LeaseStatus.STARTING
    )
    audits = dict(app.state.hm_store.lease_audit[lease.tenant_id])
    await recovery.sweep_once(app.state.hm_store, payment, app.state.contract_client)
    assert app.state.hm_store.lease_audit[lease.tenant_id] == audits


async def test_event_only_wakes_owner_and_replay_does_not_repeat(
    app, http_client, tenant_headers
):
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    event = PaymentSucceededPayload(
        tenant_id=lease.tenant_id,
        billing_record_id=lease.billing_record_id,
        amount_cents=999999,
        currency="usdc",
        user_id=uuid.uuid4(),
    )
    result = await apply_payment_succeeded(app.state.hm_store, event, payment)
    assert result.status is LeaseStatus.OFFERED
    payment.owner_records[(str(lease.tenant_id), str(lease.id))]["status"] = "succeeded"
    result = await apply_payment_succeeded(app.state.hm_store, event, payment)
    assert (
        result.status is LeaseStatus.STARTING
        and result.gross_cents == lease.creation_intent["amount_cents"]
    )
    audits = dict(app.state.hm_store.lease_audit[lease.tenant_id])
    await apply_payment_succeeded(app.state.hm_store, event, payment)
    assert app.state.hm_store.lease_audit[lease.tenant_id] == audits


async def test_unpaid_expiry_closes_before_refund_and_never_starts(
    app, http_client, tenant_headers, monkeypatch
):
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    calls = []

    async def unavailable(**kwargs):
        current = app.state.hm_store.leases_for(lease.tenant_id)[lease.id]
        assert current.status is LeaseStatus.FAILED and current.refund_pending
        calls.append(kwargs)
        raise HTTPException(409, "Awaiting capture")

    monkeypatch.setattr(payment, "uncharge_undelivered", unavailable)
    await recovery.sweep_once(
        app.state.hm_store,
        payment,
        app.state.contract_client,
        now=lease.created_at + checkout_window() + timedelta(seconds=1),
    )
    current = app.state.hm_store.leases_for(lease.tenant_id)[lease.id]
    assert current.status is LeaseStatus.FAILED and calls
    payment.owner_records[(str(lease.tenant_id), str(lease.id))]["status"] = "succeeded"
    await recovery.sweep_once(app.state.hm_store, payment, app.state.contract_client)
    assert (
        app.state.hm_store.leases_for(lease.tenant_id)[lease.id].status
        is LeaseStatus.FAILED
    )
    assert calls[0]["idempotency_key"] == calls[-1]["idempotency_key"]


def test_v0_openapi_summary_and_projection(app):
    operation = app.openapi()["paths"]["/api/v1/hypermesh/leases"]["post"]
    assert "USD" in operation["summary"] and "USDC" not in operation["summary"]
    schema = app.openapi()["components"]["schemas"]["LeaseCheckout"]
    assert "payment_status" in schema["properties"]
    assert "checkout_url" not in schema["properties"]


async def test_http_usd_quote_checkout_and_status_use_payment_owner_contract(monkeypatch):
    monkeypatch.setenv("PAYMENT_LEASE_CURRENCY", "usd")
    tenant_id, lease_id, billing_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    authorization = "Bearer renter-fixture"
    base_path = "/api/v1/payments/usd/lease-payments"
    seen = []

    def owner(request):
        seen.append((request.method, request.url.path))
        assert request.headers["Authorization"] == authorization
        assert request.headers["X-Tenant-ID"] == str(tenant_id)
        assert "X-Internal-Token" not in request.headers
        payload = {
            "billing_record_id": str(billing_id),
            "currency": "usd",
            "amount_cents": 150,
        }
        if request.url.path == base_path:
            assert request.headers["Idempotency-Key"] == str(lease_id)
            assert json.loads(request.content) == {
                "amount_cents": 150,
                "metadata": {"lease_id": str(lease_id)},
            }
            return httpx.Response(201, json=payload)
        assert request.method == "GET"
        assert "Idempotency-Key" not in request.headers
        return httpx.Response(200, json={**payload, "status": "succeeded"})

    client = HttpPaymentClient("https://payment.test")
    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kwargs: async_client(transport=httpx.MockTransport(owner), **kwargs),
    )
    identity = {"tenant_id": tenant_id, "authorization": authorization}
    quote = await client.create_lease_payment(
        **identity, amount_cents=150, metadata={"lease_id": str(lease_id)}
    )
    assert quote.billing_record_id == billing_id
    status = await client.payment_status(
        **identity, billing_record_id=billing_id, expected_amount_cents=150
    )
    assert status.status == "paid"
    assert seen == [
        ("POST", base_path),
        ("GET", f"{base_path}/{billing_id}"),
    ]
    with pytest.raises(PaymentCheckoutError) as exc:
        await client.payment_status(
            **identity, billing_record_id=billing_id, expected_amount_cents=151
        )
    assert exc.value.code == "payment_response_mismatch"


async def test_owner_outage_does_not_classify_unknown_payment_as_unpaid(
    app, http_client, tenant_headers, monkeypatch
):
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    original = payment.read_lease_payment

    async def unavailable(**kwargs):
        raise HTTPException(503, "Payment owner unavailable")

    monkeypatch.setattr(payment, "read_lease_payment", unavailable)
    now = lease.created_at + checkout_window() + timedelta(seconds=1)
    await recovery.sweep_once(
        app.state.hm_store, payment, app.state.contract_client, now=now
    )
    assert (
        app.state.hm_store.leases_for(lease.tenant_id)[lease.id].status
        is LeaseStatus.OFFERED
    )
    monkeypatch.setattr(payment, "read_lease_payment", original)
    owner = payment.owner_records[(str(lease.tenant_id), str(lease.id))]
    owner.update(status="succeeded", paid_at=(now - timedelta(seconds=2)).isoformat())
    await recovery.sweep_once(
        app.state.hm_store, payment, app.state.contract_client, now=now
    )
    assert (
        app.state.hm_store.leases_for(lease.tenant_id)[lease.id].status
        is LeaseStatus.STARTING
    )


@pytest.mark.parametrize(
    "offset,expected",
    [(-1, LeaseStatus.STARTING), (1, LeaseStatus.FAILED), (None, LeaseStatus.OFFERED)],
)
async def test_owner_payment_time_controls_delayed_reconciliation(
    app, http_client, tenant_headers, offset, expected
):
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    owner = payment.owner_records[(str(lease.tenant_id), str(lease.id))]
    from datetime import datetime

    deadline = datetime.fromisoformat(lease.creation_intent["checkout_expires_at"])
    owner["status"] = "succeeded"
    if offset is not None:
        owner["paid_at"] = (deadline + timedelta(seconds=offset)).isoformat()
    await recovery.sweep_once(
        app.state.hm_store,
        payment,
        app.state.contract_client,
        now=deadline + timedelta(seconds=30),
    )
    assert app.state.hm_store.leases_for(lease.tenant_id)[lease.id].status is expected


async def test_resume_and_read_keep_one_lease_and_checkout(app, http_client, tenant_headers, monkeypatch):
    lease = await offer(app, http_client, tenant_headers)
    payment = app.state.payment_client
    original = payment.payment_status
    calls = []
    async def create(**kwargs):
        calls.append(kwargs)
        return await original(**kwargs)
    monkeypatch.setattr(payment, 'payment_status', create)
    path = f'/api/v1/hypermesh/leases/{lease.id}'
    read = await http_client.get(path + '/payment', headers=tenant_headers)
    assert read.status_code == 200 and read.json()['payment_status'] == 'pending'
    assert len(calls) == 1
    for _ in range(2):
        resumed = await http_client.post(path + '/checkout', headers=tenant_headers)
        assert resumed.status_code == 200
        assert resumed.json()["billing_record_id"] == read.json()["billing_record_id"]
    assert len(calls) == 3
    assert all(c["billing_record_id"] == lease.billing_record_id for c in calls)
    assert len(app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)) == 1


async def test_expired_read_is_nonmutating_and_resume_refuses(app, http_client, tenant_headers, monkeypatch):
    lease = await offer(app, http_client, tenant_headers)
    import hypermesh_service.lease_checkout as checkout
    monkeypatch.setattr(checkout, 'checkout_expired', lambda *args, **kwargs: True)
    path = f'/api/v1/hypermesh/leases/{lease.id}'
    read = await http_client.get(path + '/payment', headers=tenant_headers)
    assert read.status_code == 200 and read.json()['payment_status'] == 'expired'
    assert "checkout_url" not in read.json()
    assert (await http_client.post(path + '/checkout', headers=tenant_headers)).status_code == 410
    assert app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)[lease.id].status is LeaseStatus.OFFERED


@pytest.mark.parametrize('method,suffix', [('get','payment'), ('post','checkout')])
async def test_payment_projection_rechecks_lease_owner(app, http_client, tenant_headers, method, suffix):
    lease = await offer(app, http_client, tenant_headers)
    store = app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)
    store[lease.id] = lease.model_copy(update={'renter_user_id': uuid.uuid4()})
    response = await getattr(http_client, method)(f'/api/v1/hypermesh/leases/{lease.id}/{suffix}', headers=tenant_headers)
    assert response.status_code == 404


@pytest.mark.parametrize("method,suffix", [("get", "payment"), ("post", "checkout")])
async def test_payment_projection_refuses_changed_organization(app, http_client, tenant_headers, method, suffix):
    lease = await offer(app, http_client, tenant_headers)
    store = app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)
    store[lease.id] = lease.model_copy(update={"renter_organization_id": uuid.uuid4()})
    response = await getattr(http_client, method)(f"/api/v1/hypermesh/leases/{lease.id}/{suffix}", headers=tenant_headers)
    assert response.status_code == 404


async def test_paid_status_survives_checkout_deadline(app, http_client, tenant_headers, monkeypatch):
    lease = await offer(app, http_client, tenant_headers)
    app.state.payment_client.owner_records[(str(lease.tenant_id), str(lease.id))]["status"] = "succeeded"
    import hypermesh_service.lease_checkout as checkout
    monkeypatch.setattr(checkout, "checkout_expired", lambda *args, **kwargs: True)
    response = await http_client.get(f"/api/v1/hypermesh/leases/{lease.id}/payment", headers=tenant_headers)
    assert response.status_code == 200
    assert response.json()["payment_status"] == "paid"
    assert "checkout_url" not in response.json()
