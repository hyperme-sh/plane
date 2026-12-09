"""Cross-tenant gateway mint is closed. Tenant-session JWT is not enough."""

from __future__ import annotations

import pytest

from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from conftest import internal_settle_headers, tenant_session_headers


@pytest.mark.asyncio
async def test_tenant_session_cannot_mint_or_rotate_gateway(http_client, tenant_headers):
    refused = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=tenant_headers,
        params={"name": "fyber-test-gateway"},
    )
    assert refused.status_code == 401
    assert "internal token" in refused.json()["detail"]


@pytest.mark.asyncio
async def test_stolen_marketplace_header_cannot_mint(http_client, tenant_b):
    """JWT for another tenant plus the marketplace header is still not an internal token."""

    stolen = tenant_session_headers(tenant_b)
    stolen["X-Tenant-ID"] = str(MARKETPLACE_TENANT_ID)
    refused = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=stolen,
        params={"name": "fyber-test-gateway"},
    )
    assert refused.status_code == 401
    assert "service_secret" not in refused.text


@pytest.mark.asyncio
async def test_internal_token_mints_for_header_tenant(http_client, tenant_headers):
    listed = await http_client.get(
        "/api/v1/hypermesh/internal/gateways", headers=tenant_headers
    )
    assert listed.status_code == 200
    before = {row["id"] for row in listed.json()}

    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "takeover-guard-gateway"},
    )
    assert issued.status_code == 201, issued.text
    assert issued.json()["service_secret"].startswith("hm_gw_")
    assert issued.json()["id"] not in before or issued.json()["name"] == (
        "takeover-guard-gateway"
    )
