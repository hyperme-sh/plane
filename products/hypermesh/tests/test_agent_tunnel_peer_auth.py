from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Device-secret auth for POST /agent/tunnel/peer.

The edge forwards this path. hypermesh-service still requires the host
device secret. A non-hm_dev_ bearer, a missing bearer, a wrong secret, and
another tenant's X-Tenant-ID stay 401. The host private key is never stored
or returned.
"""


import asyncio
import threading
import uuid

import pytest

from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.tunnels import generate_wg_keypair
from conftest import (
    DEFAULT_RENTER_SUB,
    agent_headers,
    enroll_seed_secret,
    internal_settle_headers,
)


@pytest.mark.asyncio
async def test_tunnel_peer_accepts_device_secret_and_rejects_others(
    http_client, tenant_headers, tenant_b
):
    renter = uuid.uuid4()
    offered = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p1_hardware",
            "class_id": "agx-large",
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert offered.status_code == 201, offered.text
    lease = offered.json()
    paid = await http_client.post(
        "/api/v1/hypermesh/internal/payment-succeeded",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={
            "tenant_id": str(MARKETPLACE_TENANT_ID),
            "billing_record_id": lease["billing_record_id"],
            "amount_cents": 800,
            "currency": "usd",
            "user_id": str(renter),
        },
    )
    assert paid.status_code == 200, paid.text
    assert paid.json()["status"] == "starting"

    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "uptime_s": 3},
    )
    assert beat.status_code == 200, beat.text

    _, host_pub = generate_wg_keypair()
    body = {"peer_public_key": host_pub}
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json=body,
    )
    assert posted.status_code == 200, posted.text
    assert posted.json()["peer_public_key"] == host_pub
    assert "peer_private_key" not in posted.json()

    wrong = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=agent_headers(tenant_headers, "hm_dev_not-a-real-secret"),
        json=body,
    )
    assert wrong.status_code == 401, wrong.text

    missing = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers={"X-Tenant-ID": headers["X-Tenant-ID"]},
        json=body,
    )
    assert missing.status_code == 401, missing.text

    other_tenant = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers={
            "X-Tenant-ID": str(tenant_b),
            "Authorization": f"Bearer {secret}",
        },
        json=body,
    )
    assert other_tenant.status_code == 401, other_tenant.text

    for token in ("not-a-jwt", "hm_site_cottage-token"):
        denied = await http_client.post(
            "/api/v1/hypermesh/agent/tunnel/peer",
            headers=agent_headers(tenant_headers, token),
            json=body,
        )
        assert denied.status_code == 401, denied.text
        assert not 200 <= denied.status_code < 300
        assert "peer_public_key" not in denied.json()
        assert "peer_private_key" not in denied.json()

    again = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert again.status_code == 200, again.text
    assert again.json()["peer_public_key"] == host_pub
    assert "peer_private_key" not in again.json()


@pytest.mark.asyncio
async def test_tunnel_peer_write_does_not_block_health(app, http_client, monkeypatch):
    from hypermesh_service.interfaces.api import routes

    store = app.state.hm_store
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]

    async def authenticated_device(request, store, device_id):
        return device

    monkeypatch.setattr(routes, "_require_device_auth", authenticated_device)
    monkeypatch.setattr(store, "tunnel_for_device", lambda *_: None)
    _, host_pub = generate_wg_keypair()
    persist = store._persist
    upsert = persist.upsert
    started = asyncio.Event()
    release = threading.Event()
    loop = asyncio.get_running_loop()

    def wait_for_health(table, tenant_id, key, payload):
        if table == "devices" and payload.get("wg_public_key") == host_pub:
            loop.call_soon_threadsafe(started.set)
            assert release.wait(timeout=5), "device write blocked the API event loop"
        return upsert(table, tenant_id, key, payload)

    monkeypatch.setattr(persist, "upsert", wait_for_health)
    posting = asyncio.create_task(http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        json={"peer_public_key": host_pub},
    ))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        health = await http_client.get("/api/v1/health/")
        assert health.status_code == 200, health.text
        assert not posting.done()
    finally:
        release.set()
        posted = await posting
    assert posted.status_code == 404, posted.text
    assert store.devices_for(MARKETPLACE_TENANT_ID)[device.id].wg_public_key == host_pub
