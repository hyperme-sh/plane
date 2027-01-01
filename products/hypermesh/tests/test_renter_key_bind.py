"""Renter key fingerprints ride GET /gateway/tickets. Internal token registers them."""

from __future__ import annotations

import pytest

from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.ticket import renter_key_fingerprint
from conftest import internal_settle_headers, tenant_session_headers


@pytest.mark.asyncio
async def test_internal_token_registers_fingerprint_on_ticket_pull(
    http_client, tenant_headers
):
    fingerprint = renter_key_fingerprint("pk_live.accepted-secret")
    registered = await http_client.post(
        "/api/v1/hypermesh/internal/renter-key-fingerprints",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"fingerprint": fingerprint},
    )
    assert registered.status_code == 201, registered.text
    assert registered.json()["fingerprint"] == fingerprint

    gateway = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway"},
    )
    assert gateway.status_code == 201, gateway.text
    secret = gateway.json()["service_secret"]
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers={**tenant_headers, "Authorization": f"Bearer {secret}"},
    )
    assert pulled.status_code == 200, pulled.text
    assert fingerprint in pulled.json()["key_fingerprints"]
    assert fingerprint not in pulled.json()["ir_key_fingerprints"]
    assert "accepted-secret" not in pulled.text


@pytest.mark.asyncio
async def test_internal_token_registers_ir_fingerprint_on_ticket_pull(
    http_client, tenant_headers
):
    fingerprint = renter_key_fingerprint("pk_live.ir-secret")
    registered = await http_client.post(
        "/api/v1/hypermesh/internal/ir-key-fingerprints",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"fingerprint": fingerprint},
    )
    assert registered.status_code == 201, registered.text
    assert registered.json()["fingerprint"] == fingerprint

    gateway = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway-ir"},
    )
    assert gateway.status_code == 201, gateway.text
    secret = gateway.json()["service_secret"]
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers={**tenant_headers, "Authorization": f"Bearer {secret}"},
    )
    assert pulled.status_code == 200, pulled.text
    assert fingerprint in pulled.json()["ir_key_fingerprints"]
    assert fingerprint not in pulled.json()["key_fingerprints"]
    assert "ir-secret" not in pulled.text


@pytest.mark.asyncio
async def test_tenant_session_cannot_register_fingerprint(http_client, tenant_headers):
    fingerprint = renter_key_fingerprint("pk_live.rejected-secret")
    refused = await http_client.post(
        "/api/v1/hypermesh/internal/renter-key-fingerprints",
        headers=tenant_headers,
        json={"fingerprint": fingerprint},
    )
    assert refused.status_code == 401

    stolen = tenant_session_headers(MARKETPLACE_TENANT_ID)
    stolen_refused = await http_client.post(
        "/api/v1/hypermesh/internal/renter-key-fingerprints",
        headers=stolen,
        json={"fingerprint": fingerprint},
    )
    assert stolen_refused.status_code == 401


@pytest.mark.asyncio
async def test_revoke_drops_fingerprint_from_ticket_pull_and_index(http_client, tenant_headers, monkeypatch):
    def grant(request, client, audience, scope):
        assert (client, audience, scope) == ("svc-gateway", "plane", "plane.gateway.index")
        assert request.headers["authorization"] == "Bearer service"

    monkeypatch.setattr("hypermesh_service.service_access.require_service", grant)
    fingerprint = renter_key_fingerprint("pk_live.revoke-me")
    registered = await http_client.post(
        "/api/v1/hypermesh/internal/renter-key-fingerprints",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"fingerprint": fingerprint},
    )
    assert registered.status_code == 201, registered.text

    index = await http_client.get(
        "/api/v1/hypermesh/internal/renter-key-index",
        headers={"Authorization": "Bearer service"},
    )
    assert index.status_code == 200, index.text
    assert any(row["fingerprint"] == fingerprint for row in index.json()["keys"])

    revoked = await http_client.post(
        "/api/v1/hypermesh/internal/renter-key-fingerprints/revoke",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        json={"fingerprint": fingerprint},
    )
    assert revoked.status_code == 200, revoked.text

    gateway = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "fyber-test-gateway-revoke"},
    )
    assert gateway.status_code == 201, gateway.text
    secret = gateway.json()["service_secret"]
    pulled = await http_client.get(
        "/api/v1/hypermesh/gateway/tickets",
        headers={**tenant_headers, "Authorization": f"Bearer {secret}"},
    )
    assert pulled.status_code == 200, pulled.text
    body = pulled.json()
    assert fingerprint not in body["key_fingerprints"]
    assert fingerprint in body["revoked_key_fingerprints"]
    again = await http_client.get(
        "/api/v1/hypermesh/internal/renter-key-index",
        headers={"Authorization": "Bearer service"},
    )
    assert all(row["fingerprint"] != fingerprint for row in again.json()["keys"])
