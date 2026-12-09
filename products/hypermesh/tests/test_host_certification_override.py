"""The retired certification override has no API."""

import pytest


@pytest.mark.asyncio
async def test_operator_cannot_create_certification_override(http_client, tenant_headers):
    base = "/api/v1/hypermesh/host-certification"
    spec = await http_client.get("/openapi.json")
    paths = spec.json()["paths"]
    assert f"{base}/overrides" not in paths
    assert f"{base}/devices/{{device_id}}/clear-hold" not in paths
    response = await http_client.post(f"{base}/overrides", headers=tenant_headers, json={})
    assert response.status_code == 404
