from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""GET /agent/tunnel fails closed when an allocated session has no host public key.

The plane does not mint or store a host private key. The host POSTs only
its public key to /agent/tunnel/peer.
"""


import json
import uuid

import pytest

from hypermesh_service.domain.models import (
    PEER_PUBLIC_KEY_NOT_REGISTERED,
    PEER_PUBLIC_KEY_NOT_REGISTERED_DETAIL,
    TunnelStatus,
)
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.tunnels import allocate_tunnel, generate_wg_keypair
from conftest import agent_headers, enroll_seed_secret


def _error_body() -> dict[str, str]:
    return {
        "code": PEER_PUBLIC_KEY_NOT_REGISTERED,
        "detail": PEER_PUBLIC_KEY_NOT_REGISTERED_DETAIL,
    }


@pytest.mark.asyncio
async def test_allocated_sync_without_host_public_key_is_typed_409(
    http_client, app, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    store = app.state.hm_store
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
    )
    assert tunnel.peer_private_key is None
    assert tunnel.peer_public_key in (None, "")
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert device.wg_public_key in (None, "")

    failed = await http_client.get(
        "/api/v1/hypermesh/agent/tunnel",
        headers=agent_headers(tenant_headers, secret),
    )
    assert failed.status_code == 409
    assert failed.json() == _error_body()
    assert "tunnel_id" not in failed.json()
    assert "peer_private_key" not in failed.json()
    assert "peer_public_key" not in failed.json()
    kept = store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id]
    assert kept.peer_private_key is None
    assert kept.status is TunnelStatus.ALLOCATED


@pytest.mark.asyncio
async def test_allocated_sync_with_registered_public_key_is_200(
    http_client, app, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    store = app.state.hm_store
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
    )
    _, host_pub = generate_wg_keypair()
    posted = await http_client.post(
        "/api/v1/hypermesh/agent/tunnel/peer",
        headers=headers,
        json={"peer_public_key": host_pub},
    )
    assert posted.status_code == 200, posted.text
    assert "peer_private_key" not in posted.json()

    synced = await http_client.get("/api/v1/hypermesh/agent/tunnel", headers=headers)
    assert synced.status_code == 200, synced.text
    body = synced.json()
    assert body["status"] == "allocated"
    assert body["tunnel_id"] == str(tunnel.id)
    assert body["peer_public_key"] == host_pub
    assert "peer_private_key" not in body
    assert "code" not in body
    kept = store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id]
    assert kept.peer_private_key is None
    assert kept.peer_public_key == host_pub


@pytest.mark.asyncio
async def test_device_public_key_alone_is_enough_for_sync(
    http_client, app, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    store = app.state.hm_store
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
    )
    _, host_pub = generate_wg_keypair()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    store.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"wg_public_key": host_pub}
    )
    store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] = tunnel.model_copy(
        update={"peer_public_key": None, "peer_private_key": None}
    )

    synced = await http_client.get(
        "/api/v1/hypermesh/agent/tunnel",
        headers=agent_headers(tenant_headers, secret),
    )
    assert synced.status_code == 200, synced.text
    assert synced.json()["peer_public_key"] == host_pub
    assert "peer_private_key" not in synced.json()
    kept = store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id]
    assert kept.peer_public_key in (None, "")
    assert kept.peer_private_key is None


@pytest.mark.asyncio
async def test_revoked_sync_is_unchanged_without_a_host_public_key(
    http_client, app, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    store = app.state.hm_store
    tunnel = allocate_tunnel(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        lease_id=uuid.uuid4(),
        device_id=FYBER_AGX_DEVICE_ID,
    )
    store.tunnels_for(MARKETPLACE_TENANT_ID)[tunnel.id] = tunnel.model_copy(
        update={
            "status": TunnelStatus.REVOKED,
            "peer_public_key": None,
            "peer_private_key": None,
            "server_private_key": None,
        }
    )

    revoked = await http_client.get(
        "/api/v1/hypermesh/agent/tunnel",
        headers=agent_headers(tenant_headers, secret),
    )
    assert revoked.status_code == 200, revoked.text
    body = revoked.json()
    assert body["status"] == "revoked"
    assert body["tunnel_id"] == str(tunnel.id)
    assert body.get("peer_public_key") in (None, "")
    assert body.get("peer_private_key") is None
    assert "peer_private_key" not in body
    assert body.get("code") != PEER_PUBLIC_KEY_NOT_REGISTERED


@pytest.mark.asyncio
async def test_openapi_documents_peer_public_key_not_registered(http_client):
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    document = spec.json()
    responses = document["paths"]["/api/v1/hypermesh/agent/tunnel"]["get"]["responses"]
    assert "409" in responses
    assert "TunnelSyncError" in str(responses["409"])
    schema = document["components"]["schemas"]["TunnelSyncError"]
    assert set(schema["properties"]) == {"code", "detail"}
    code_schema = json.dumps(schema["properties"]["code"])
    assert PEER_PUBLIC_KEY_NOT_REGISTERED in code_schema
    description = responses["409"]["description"]
    assert "/api/v1/hypermesh/agent/tunnel/peer" in description
