from __future__ import annotations
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.seed import LLAMA_8B_HASH
from host_fixture import FYBER_AGX_DEVICE_ID
"""AIuditor program client: suite fetch + lab envelope hop."""


import uuid
from unittest.mock import AsyncMock

import httpx
import pytest

from hypermesh_service.catalog_pack import PACK_ID
from hypermesh_service.core_suite import resolve_core_suite
from hypermesh_service.program_client import (
    HttpProgramClient,
    LocalProgramClient,
    pick_core_suite,
    resolve_program_client,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from conftest import agent_headers, enroll_seed_secret
from conftest import as_operator

PIN = SEEDED_LLAMA_RUNTIME


@pytest.mark.asyncio
async def test_pick_core_suite_falls_back_when_local_client():
    client = LocalProgramClient()
    suite_id, catalog_id = await pick_core_suite(
        client, tenant_id=MARKETPLACE_TENANT_ID, class_id="agx-large"
    )
    assert (suite_id, catalog_id) == resolve_core_suite("agx-large")
    assert client.suite_calls[0]["class_id"] == "agx-large"


@pytest.mark.asyncio
async def test_http_suite_prefers_aiuditor_membership():
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/api/v1/aiuditor/suite")
        assert request.url.params.get("class_id") == "agx-large"
        assert request.headers.get("X-Internal-Token") == "tok"
        return httpx.Response(
            200,
            json=[
                {
                    "id": str(uuid.uuid4()),
                    "tenant_id": str(MARKETPLACE_TENANT_ID),
                    "class_id": "agx-large",
                    "catalog_id": CATALOG_LLAMA_8B,
                    "pack_id": PACK_ID,
                    "created_at": "2026-09-22T00:00:00Z",
                }
            ],
        )

    transport = httpx.MockTransport(handler)
    client = HttpProgramClient(
        "http://aiuditor.test", internal_token="tok", transport=transport
    )
    suite_id, catalog_id = await pick_core_suite(
        client, tenant_id=MARKETPLACE_TENANT_ID, class_id="agx-large"
    )
    assert suite_id == PACK_ID
    assert catalog_id == CATALOG_LLAMA_8B


@pytest.mark.asyncio
async def test_program_readers_select_the_token_for_the_verified_tenant(monkeypatch):
    fixture = uuid.uuid4()
    monkeypatch.setenv("AIUDITOR_SERVICE_URL", "https://aiuditor.test")
    monkeypatch.setenv("AIUDITOR_INTERNAL_TOKEN", "primary")
    monkeypatch.setenv("AIUDITOR_ADDITIONAL_PROGRAM_READ_TENANT_ID", str(fixture))
    monkeypatch.setenv("AIUDITOR_ADDITIONAL_PROGRAM_READ_TOKEN", "additional")
    probe = AsyncMock(return_value="ready")
    monkeypatch.setattr("hypermesh_service.onboarding_program.probe_program", probe)
    client = resolve_program_client()
    for tenant, token in ((MARKETPLACE_TENANT_ID, "primary"), (fixture, "additional")):
        assert client._headers(tenant) == {"X-Tenant-ID": str(tenant), "X-Internal-Token": token}
        assert await client.onboarding_state(tenant_id=tenant, class_id="nx-volume", nonce="n") == "ready"
        assert probe.await_args.kwargs["tenant_id"] == tenant
        assert probe.await_args.kwargs["internal_token"] == token


@pytest.mark.asyncio
async def test_http_suite_falls_back_on_error():
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, json={"detail": "down"})

    client = HttpProgramClient(
        "http://aiuditor.test",
        internal_token="tok",
        transport=httpx.MockTransport(handler),
    )
    assert await pick_core_suite(
        client, tenant_id=MARKETPLACE_TENANT_ID, class_id="nx-volume"
    ) == resolve_core_suite("nx-volume")


@pytest.mark.asyncio
@pytest.mark.parametrize("reported_hash", [LLAMA_8B_HASH, "sha256:" + "a" * 64])
async def test_unbound_or_unsustained_scorecard_cannot_publish_lab_evidence(
    http_client, tenant_headers, program_client, reported_hash
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{pulled.json()['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": reported_hash},
    )
    tagged = await http_client.post(
        "/api/v1/hypermesh/agent/scorecard",
        headers=headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "catalog_id": CATALOG_LLAMA_8B,
            "image_hash": reported_hash,
            "runtime": "nvidia",
            "prompt_pack": "pack-v1",
            "image_ref": PIN,
            "sample_ms": 800,
            "decode_tok_s": 12.5,
            "sustained": False,
            "thermal_c": 51.0,
        },
    )
    assert tagged.status_code == 200, tagged.text
    assert program_client.envelope_calls == []


@pytest.mark.asyncio
async def test_compact_cert_uses_suite_from_program_client(
    http_client, tenant_headers, program_client
):
    async def suite_for_class(*, tenant_id, class_id):
        return ("pack-v1", CATALOG_LLAMA_8B)

    program_client.suite_for_class = suite_for_class  # type: ignore[method-assign]

    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=as_operator(tenant_headers),
        json={
            "class_id": "agx-large",
            "host_org_id": "f1be0000-1ab5-4000-8000-000000000001",
            "serial": "RENTER-SUITE-01",
            "lab": False,
            "path_a": {
                "sku": "AGX Orin 64GB",
                "vendor": "NVIDIA",
                "module": "AGX Orin 64GB",
                "intake_result": "accepted",
                "identity": "renter-suite-01",
            },
        },
    )
    device = created.json()
    enroll = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": device["issued_enroll_token"]},
    )
    secret = enroll.json()["device_secret"]
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": device["id"]},
    )
    assert pulled.status_code == 200
    job = pulled.json()
    assert job["kind"] == "compact_cert"
    assert job["suite_id"] == "pack-v1"
    assert job["catalog_id"] == CATALOG_LLAMA_8B
