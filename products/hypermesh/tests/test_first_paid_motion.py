from __future__ import annotations
from controlplane_events.contracts import event_contracts
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_USDC_PUBKEY

import uuid
from datetime import datetime

import pytest
from controlplane_events.envelope import ControlPlaneEventEnvelope
from controlplane_events.payloads.payment_events import PaymentSucceededPayload

from hypermesh_service.events import (
    INSTANCE_CHECK_FAILED_V1,
    LEASE_ENDED_V1,
    LEASE_STARTED_V1,
    PAYOUT_DUE_V1,
)
from hypermesh_service.payment_succeeded import build_payment_succeeded_consumer
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from conftest import internal_settle_headers, agent_headers, enroll_seed_secret, DEFAULT_RENTER_SUB


@pytest.mark.asyncio
async def test_first_paid_motion_p2_on_fyber_agx(
    http_client, tenant_headers, event_sink, payment_client, app, monkeypatch
):
    renter = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
            "reserved_hours": 1,
        },
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    assert lease["status"] == "offered"
    assert lease["kind"] == "p2_loaded_model"
    assert lease["catalog_id"] == CATALOG_LLAMA_8B
    assert lease["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert lease["billing_record_id"]
    assert lease["billing_record_id"]
    assert lease["contract_id"]
    assert payment_client.calls
    assert "payment_method_types" not in payment_client.calls[0]
    assert payment_client.calls[0]["metadata"]["lease_id"] == lease["id"]
    assert payment_client.calls[0]["metadata"]["kind"] == "p2_loaded_model"

    paid = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 2500,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    assert paid.status_code == 200, paid.text
    starting = paid.json()
    assert starting["status"] == "starting"
    assert starting["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]

    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200, pulled.text
    start_job = pulled.json()
    assert start_job["kind"] == "lease_start"
    assert start_job["lease_id"] == lease["id"]
    assert start_job["catalog_id"] == CATALOG_LLAMA_8B
    assert start_job["runtime"] == "nvidia"
    assert start_job["image_ref"] == SEEDED_LLAMA_RUNTIME

    from hypermesh_service.tunnels import generate_wg_keypair

    _, host_pub = generate_wg_keypair()
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json={"peer_public_key": host_pub},
    )
    assert posted.status_code == 200, posted.text
    tunnel = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert tunnel.status_code == 200
    assert tunnel.json()["status"] == "allocated"
    assert tunnel.json()["peer_public_key"] == host_pub
    assert "peer_private_key" not in tunnel.json()

    started = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": LLAMA_8B_HASH},
    )
    assert started.status_code == 200
    still = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert still.json()["status"] == "starting"
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]

    ack = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    assert ack.status_code == 200, ack.text
    active = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert active.json()["status"] == "active"
    assert LEASE_STARTED_V1 in [e["event_type"] for e in event_sink]
    catalog = await http_client.get("/api/v1/hypermesh/catalog")
    row = next(item for item in catalog.json() if item["id"] == CATALOG_LLAMA_8B)
    # Checkout required a certified row. Lease start must not clear it or replace the rate.
    assert row["certified"] is True
    assert row["tokens_per_sec"] == 1
    assert row["file_hash"] == LLAMA_8B_HASH
    assert row["image_ref"] == SEEDED_LLAMA_RUNTIME

    usage = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/usage",
        headers=tenant_headers,
        params={"tokens": 1200, "loaded_hours": 1},
    )
    assert usage.json()["usage"]["token_count"] == 1200

    chat = await http_client.post(
        "/api/v1/hypermesh/renter/chat/completions",
        headers=tenant_headers,
        json={
            "lease_id": lease["id"],
            "model": CATALOG_LLAMA_8B,
            "messages": [{"role": "user", "content": "secret prompt must not be evented"}],
        },
    )
    assert chat.status_code == 409
    assert chat.json()["detail"] == "instance not ready"

    from conftest import mark_reserved_window_delivered
    mark_reserved_window_delivered(app, tenant_headers, lease["id"])

    done = await http_client.post(
        f"/api/v1/hypermesh/leases/{lease['id']}/complete",
        headers=tenant_headers,
    )
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "ended"
    types = [e["event_type"] for e in event_sink]
    assert LEASE_ENDED_V1 in types
    payouts = [e for e in event_sink if e["event_type"] == PAYOUT_DUE_V1]
    assert payouts == []
    from hypermesh_service import payment_obligations
    async def owner_rows(tenant):
        assert tenant==MARKETPLACE_TENANT_ID
        return [
            {'lease_id': lease['id'], 'status': 'pending', 'host_paid': False,
             'net_usdc_atoms': 20_500_000, 'billing_record_id': 'private'},
            {'lease_id': str(uuid.uuid4()), 'status': 'pending'},
        ]
    monkeypatch.setattr(payment_obligations,'read_obligations',owner_rows)
    listed = await http_client.get("/api/v1/hypermesh/payouts", headers=tenant_headers)
    assert listed.status_code == 200, listed.text
    owed = listed.json()
    assert len(owed) == 1
    assert owed[0]["lease_id"] == lease["id"]
    assert owed[0]["status"] == "pending"
    assert "billing_record_id" not in owed[0]
    assert owed[0]["host_paid"] is False
    assert owed[0]["net_usdc_atoms"] == 20_500_000
    dumped = str(event_sink)
    assert "secret prompt" not in dumped
    assert "issued_enroll_token" not in dumped

    audit = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}/audit",
        headers=tenant_headers,
    )
    assert audit.status_code == 200, audit.text
    statuses = [row["status"] for row in audit.json()["events"]]
    assert statuses == ["offered", "paid", "starting", "active", "ended"]
    assert "secret prompt" not in audit.text
    assert "messages" not in str(audit.json())
    for row in audit.json()["events"]:
        assert set(row) <= {
            "event_id",
            "tenant_id",
            "lease_id",
            "status",
            "kind",
            "class_id",
            "catalog_id",
            "recorded_at",
            "reason",
        }


@pytest.mark.asyncio
async def test_after_start_failed_instance_uncharges_same_billing_row(
    http_client, tenant_headers, event_sink, payment_client, app
):
    renter = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
            "reserved_hours": 1,
        },
    )
    assert created.status_code == 201, created.text
    lease = created.json()
    await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 2500,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": LLAMA_8B_HASH},
    )
    await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    active = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert active.json()["status"] == "active"
    payment_client.uncharges.clear()

    check = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "instance_check"},
    )
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{check.json()['id']}/result",
        headers=headers,
        json={"passed": False},
    )
    assert INSTANCE_CHECK_FAILED_V1 in [e["event_type"] for e in event_sink]
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "failed"
    assert payment_client.uncharges
    uncharge = payment_client.uncharges[-1]
    assert uncharge["billing_record_id"] == uuid.UUID(lease["billing_record_id"])
    assert isinstance(uncharge["failed_at"], datetime)
    stored = app.state.hm_store.leases_for(MARKETPLACE_TENANT_ID)[uuid.UUID(lease["id"])]
    assert stored.failed_at == uncharge["failed_at"]
    assert PAYOUT_DUE_V1 not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_payment_succeeded_consumer_activates_lease(
    http_client, tenant_headers, event_sink, app
):
    renter = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    lease = created.json()
    consumer = build_payment_succeeded_consumer(
        "postgresql://localhost/controlplane",
        app.state.hm_store,
        app.state.payment_client,
    )
    env = ControlPlaneEventEnvelope(
        event_type="payment.succeeded.v3",
        service=event_contracts()["events"]["payment.succeeded.v3"]["owner"],
        tenant_id=MARKETPLACE_TENANT_ID,
        payload=PaymentSucceededPayload(
            tenant_id=MARKETPLACE_TENANT_ID,
            billing_record_id=uuid.UUID(lease["billing_record_id"]),
            amount_cents=1800,
            currency="usd",
            user_id=renter,
        ).to_envelope_payload(),
    )
    model,handler=consumer.routes[env.event_type]
    await handler(env,model.model_validate(env.payload))
    await consumer.stop()
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "starting"
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_failed_lease_start_refunds_once(
    http_client, tenant_headers, event_sink, payment_client
):
    renter = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    lease = created.json()
    await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 1800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    assert start_job["image_ref"] == SEEDED_LLAMA_RUNTIME

    refused = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": False},
    )
    assert refused.status_code == 200
    assert refused.json()["status"] == "failed"
    await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "failed"
    assert len(payment_client.uncharges) == 1
    assert payment_client.uncharges[0]["billing_record_id"] == uuid.UUID(lease["billing_record_id"])
    replay = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers, json={"passed": False},
    )
    assert replay.status_code == 200
    assert len(payment_client.uncharges) == 1
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]


@pytest.mark.asyncio
async def test_lease_start_passed_without_digest_does_not_activate(
    http_client, tenant_headers, event_sink
):
    renter = uuid.uuid4()
    created = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    lease = created.json()
    await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 1800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    start_job = pulled.json()
    bare_pass = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{start_job['job_id']}/result",
        headers=headers,
        json={"passed": True},
    )
    assert bare_pass.status_code == 200
    assert bare_pass.json()["status"] == "failed"
    await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/ack",
        headers=headers,
        json={"applied": True},
    )
    current = await http_client.get(
        f"/api/v1/hypermesh/leases/{lease['id']}",
        headers=tenant_headers,
    )
    assert current.json()["status"] == "starting"
    assert LEASE_STARTED_V1 not in [e["event_type"] for e in event_sink]
