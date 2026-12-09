from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID

import pytest

from hypermesh_service.domain.models import PlaneRole
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (FYBER_TEST_GATEWAY_ID, MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import agent_headers, internal_settle_headers
from conftest import as_operator


def _device_body(serial: str, identity: str, host_org: str, role: str | None = None) -> dict:
    body: dict = {
        "class_id": "nx-volume",
        "host_org_id": host_org,
        "serial": serial,
        "path_a": {
            "sku": "Super J4012",
            "vendor": "Seeed",
            "module": "Orin NX 16GB",
            "intake_result": "accepted",
            "identity": identity,
        },
    }
    if role is not None:
        body["role"] = role
    return body


def test_seed_pins_host_and_gateway_roles():
    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    gateway = store.gateways_for(MARKETPLACE_TENANT_ID)[FYBER_TEST_GATEWAY_ID]
    assert device.role is PlaneRole.HOST
    assert gateway.role is PlaneRole.GATEWAY


def test_role_survives_persist_bounce():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    device = first.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    first.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"role": PlaneRole.PLANE}
    )
    restored = HypermeshStore(session)
    assert restored.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID].role is PlaneRole.PLANE
    assert restored.gateways_for(MARKETPLACE_TENANT_ID)[FYBER_TEST_GATEWAY_ID].role is PlaneRole.GATEWAY


@pytest.mark.asyncio
async def test_enroll_defaults_role_host(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body("SEEED-NX-ROLE-01", "seeed-j4012-role", "f1be0000-1ab5-4000-8000-000000000099"),
    )
    assert created.status_code == 201, created.text
    assert created.json()["role"] == "host"
    raw = created.json()["issued_enroll_token"]
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": raw},
    )
    assert enrolled.status_code == 200, enrolled.text
    assert enrolled.json()["role"] == "host"
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=as_operator(tenant_headers))
    row = next(item for item in listed.json() if item["id"] == enrolled.json()["device_id"])
    assert row["role"] == "host"


@pytest.mark.asyncio
async def test_mint_role_survives_enroll(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body("SEEED-NX-ROLE-02", "seeed-j4012-role-2", "f1be0000-1ab5-4000-8000-000000000098"),
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    minted = await http_client.post(
        f"/api/v1/hypermesh/devices/{device_id}/enroll-token",
        headers=as_operator(tenant_headers),
        json={"role": "plane"},
    )
    assert minted.status_code == 200, minted.text
    assert minted.json()["role"] == "plane"
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": minted.json()["enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    assert enrolled.json()["role"] == "plane"
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=as_operator(tenant_headers))
    row = next(item for item in listed.json() if item["id"] == enrolled.json()["device_id"])
    assert row["role"] == "plane"
    secret = enrolled.json()["device_secret"]
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, secret),
        json={"device_id": enrolled.json()["device_id"], "uptime_s": 3},
    )
    assert beat.status_code == 200


@pytest.mark.asyncio
async def test_device_create_pins_role_before_enroll(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body(
            "SEEED-NX-ROLE-CREATE",
            "seeed-j4012-role-create",
            "f1be0000-1ab5-4000-8000-000000000096",
            role="plane",
        ),
    )
    assert created.status_code == 201, created.text
    assert created.json()["role"] == "plane"
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": created.json()["issued_enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    assert enrolled.json()["role"] == "plane"


@pytest.mark.asyncio
async def test_agent_cannot_escalate_to_plane(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body("SEEED-NX-ROLE-ESC", "seeed-j4012-role-esc", "f1be0000-1ab5-4000-8000-000000000095"),
    )
    raw = created.json()["issued_enroll_token"]
    refused = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": raw, "role": "plane"},
    )
    assert refused.status_code == 422, refused.text
    listed = await http_client.get("/api/v1/hypermesh/devices", headers=as_operator(tenant_headers))
    row = next(item for item in listed.json() if item["id"] == created.json()["id"])
    assert row["role"] == "host"
    assert row["enrolled"] is False


@pytest.mark.asyncio
async def test_enroll_rejects_unknown_role(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body("SEEED-NX-ROLE-03", "seeed-j4012-role-3", "f1be0000-1ab5-4000-8000-000000000097"),
    )
    raw = created.json()["issued_enroll_token"]
    refused = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": raw, "role": "renter"},
    )
    assert refused.status_code == 422


@pytest.mark.asyncio
async def test_enroll_token_rejects_unknown_role(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body("SEEED-NX-ROLE-04", "seeed-j4012-role-4", "f1be0000-1ab5-4000-8000-000000000094"),
    )
    refused = await http_client.post(
        f"/api/v1/hypermesh/devices/{created.json()['id']}/enroll-token",
        headers=as_operator(tenant_headers),
        json={"role": "renter"},
    )
    assert refused.status_code == 422


@pytest.mark.asyncio
async def test_empty_mint_body_keeps_existing_role(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json=_device_body(
            "SEEED-NX-ROLE-EMPTY",
            "seeed-j4012-role-empty",
            "f1be0000-1ab5-4000-8000-000000000093",
            role="plane",
        ),
    )
    assert created.status_code == 201, created.text
    assert created.json()["role"] == "plane"
    minted = await http_client.post(
        f"/api/v1/hypermesh/devices/{created.json()['id']}/enroll-token",
        headers=as_operator(tenant_headers),
        json={},
    )
    assert minted.status_code == 200, minted.text
    assert minted.json()["role"] == "plane"
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": minted.json()["enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    assert enrolled.json()["role"] == "plane"


@pytest.mark.asyncio
async def test_seed_agx_remint_stays_host(http_client, tenant_headers):
    issued = await http_client.post(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/enroll-token",
        headers=as_operator(tenant_headers),
    )
    assert issued.status_code == 200, issued.text
    assert issued.json()["role"] == "host"
    enrolled = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": issued.json()["enroll_token"]},
    )
    assert enrolled.status_code == 200, enrolled.text
    assert enrolled.json()["role"] == "host"


@pytest.mark.asyncio
async def test_gateway_join_pins_gateway_role(http_client, tenant_headers):
    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway"},
    )
    assert issued.status_code == 201, issued.text
    assert issued.json()["role"] == "gateway"
    listed = await http_client.get("/api/v1/hypermesh/internal/gateways", headers=tenant_headers)
    row = next(item for item in listed.json() if item["id"] == issued.json()["id"])
    assert row["role"] == "gateway"
    assert "service_secret" not in row
