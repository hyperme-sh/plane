from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""Operator de-enroll retires the host credential and the standing WG peer."""


import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.deenroll import deenroll_device
from hypermesh_service.domain.models import (
    IssuedTicket,
    JobKind,
    JobStatus,
    Lease,
    LeaseKind,
    LeaseStatus,
    SellState,
    TunnelStatus,
)
from hypermesh_service.events import DEVICE_DEENROLLED_V1
from hypermesh_service.seed import (CATALOG_LLAMA_8B, FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID)
from hypermesh_service.persist import _sql_row, _tunnel_from_row, dump_for_persist
from hypermesh_service.store import new_seeded_store
from hypermesh_service.tunnels import allocate_tunnel
from conftest import DEFAULT_RENTER_SUB, agent_headers, enroll_seed_secret


@pytest.mark.asyncio
async def test_deenroll_drops_secret_and_refuses_agent(
    http_client, tenant_headers, event_sink
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    retired = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/deenroll",
        headers=tenant_headers,
    )
    assert retired.status_code == 200, retired.text
    body = retired.json()
    assert body["enrolled"] is False
    assert body["id"] == str(FYBER_AGX_DEVICE_ID)
    assert "device_secret" not in body
    assert "device_secret_hash" not in body
    assert DEVICE_DEENROLLED_V1 in [e["event_type"] for e in event_sink]
    dumped = str(event_sink)
    assert secret not in dumped
    assert "hm_dev_" not in dumped

    refused = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, secret),
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "uptime_s": 1},
    )
    assert refused.status_code == 401

    again = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/deenroll",
        headers=tenant_headers,
    )
    assert again.status_code == 200
    assert [e["event_type"] for e in event_sink].count(DEVICE_DEENROLLED_V1) == 1


@pytest.mark.asyncio
async def test_deenroll_blocks_new_lease_until_reenroll(
    http_client, tenant_headers
):
    await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/deenroll",
        headers=tenant_headers,
    )
    offered = await http_client.post(
        "/api/v1/hypermesh/leases",
        headers=tenant_headers,
        json={"request_id": str(uuid.uuid4()),
            "kind": "p2_loaded_model",
            "catalog_id": CATALOG_LLAMA_8B,
            "renter_user_id": DEFAULT_RENTER_SUB,
        },
    )
    assert offered.status_code == 409

    token = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/enroll-token",
        headers=tenant_headers,
    )
    assert token.status_code == 410, token.text


@pytest.mark.asyncio
async def test_deenroll_fails_live_lease_and_revokes_host_peer():
    store = new_seeded_store()
    lease_id = uuid.uuid4()
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease_id] = Lease(
        id=lease_id,
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id=CATALOG_LLAMA_8B,
        device_id=FYBER_AGX_DEVICE_ID,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.tickets_for(MARKETPLACE_TENANT_ID)[lease_id] = IssuedTicket(
        lease_id=lease_id,
        device_id=FYBER_AGX_DEVICE_ID,
        assigned_gateway_id=FYBER_TEST_GATEWAY_ID,
        client_address=tunnel.client_address,
        exp=datetime.now(UTC),
        ticket="live-ticket",
    )
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"enrolled": True, "device_secret_hash": "not-a-real-hash"}
    )

    started = datetime.now(UTC)
    retired = await deenroll_device(
        store, MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID, actor="session:host-owner",
    )
    assert retired.enrolled is False
    assert retired.device_secret_hash is None
    assert retired.sell_state is SellState.PAUSED
    assert lease_id not in store.tickets_for(MARKETPLACE_TENANT_ID)
    assert lease_id in store.revoked_tickets_for(MARKETPLACE_TENANT_ID)
    assert store.leases_for(MARKETPLACE_TENANT_ID)[lease_id].status is LeaseStatus.FAILED
    revoked = store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id]
    assert revoked.status is TunnelStatus.REVOKED
    assert revoked.peer_private_key is None
    assert revoked.server_private_key is None
    assert started <= revoked.revoked_at <= datetime.now(UTC)
    assert revoked.revoked_by == "session:host-owner"
    assert revoked.revoke_reason == "device_deenrolled"
    assert _tunnel_from_row(_sql_row("tunnels", dump_for_persist(revoked))) == revoked
    assert "revoked_by" not in revoked.to_agent_response().model_dump()
    assert "revoked_by" not in revoked.to_gateway_response().model_dump()
    await deenroll_device(
        store, MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID, actor="session:retry",
    )
    assert store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] == revoked
    stops = [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.kind is JobKind.LEASE_STOP and job.lease_id == lease_id
    ]
    assert len(stops) == 1
    assert stops[0].status is JobStatus.PENDING


@pytest.mark.asyncio
async def test_deenroll_unknown_device_is_404(http_client, tenant_headers):
    missing = await http_client.post(
        f"/api/v1/hypermesh/devices/{uuid.uuid4()}/deenroll",
        headers=tenant_headers,
    )
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_device_secret_cannot_deenroll(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    refused = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/deenroll",
        headers=agent_headers(tenant_headers, secret),
    )
    assert refused.status_code in {401, 403}
    still = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, secret),
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "uptime_s": 1},
    )
    assert still.status_code == 200
