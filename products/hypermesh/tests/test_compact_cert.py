from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_HOST_ORG_ID
"""Lab envelope vs enrolled compact-cert split."""


import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.catalog_pack import PACK_ID
from hypermesh_service.core_suite import CORE_SUITE_ID, resolve_core_suite
from hypermesh_service.domain.models import (
    Device,
    HardwareClassId,
    JobStatus,
    LoadedInstanceState,
    PathAAttest,
    PathBState,
    PlaneRole,
)
from hypermesh_service.host_certification import (
    LAB_ENVELOPE_REQUIRES_LAB,
    ready_lab_devices,
)
from hypermesh_service.seed import (CATALOG_LLAMA_8B, MARKETPLACE_TENANT_ID)
from hypermesh_service.runtime_images import SEEDED_LLAMA_RUNTIME
from hypermesh_service.store import new_seeded_store
from conftest import agent_headers, enroll_seed_secret

PIN = SEEDED_LLAMA_RUNTIME


def test_core_suite_seam_mirrors_pack_v1():
    suite_id, catalog_id = resolve_core_suite(HardwareClassId.AGX_LARGE)
    assert suite_id == CORE_SUITE_ID == PACK_ID
    assert catalog_id == CATALOG_LLAMA_8B
    assert resolve_core_suite(HardwareClassId.NX_VOLUME) == (PACK_ID, "llama-3.1-8b-q4-nx")


def test_harness_seed_keeps_placeholder_lab_for_callers():
    """Known-host inventory does not declare the placeholder as lab.

    The test conftest marks the row lab so existing soak tests have a box.
    The deployable seed never does.
    """

    store = new_seeded_store()
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert device.lab is True
    ready = ready_lab_devices(store, MARKETPLACE_TENANT_ID, HardwareClassId.AGX_LARGE)
    assert [row.id for row in ready] == [FYBER_AGX_DEVICE_ID]


@pytest.mark.asyncio
async def test_lab_enroll_queues_path_b_envelope(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200, pulled.text
    body = pulled.json()
    assert body["kind"] == "path_b"
    assert body["catalog_id"] is None


@pytest.mark.asyncio
async def test_enrolled_non_lab_queues_compact_cert(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json={
            "class_id": "agx-large",
            "host_org_id": str(FYBER_HOST_ORG_ID),
            "serial": "RENTER-AGX-001",
            "lab": False,
            "path_a": {
                "sku": "AGX Orin 64GB",
                "vendor": "NVIDIA",
                "module": "AGX Orin 64GB",
                "intake_result": "accepted",
                "identity": "renter-agx-001",
            },
        },
    )
    assert created.status_code == 201, created.text
    device = created.json()
    assert device["lab"] is False
    token = device["issued_enroll_token"]
    enroll = await http_client.post(
        "/api/v1/hypermesh/agent/enroll",
        headers=tenant_headers,
        json={"enroll_token": token},
    )
    assert enroll.status_code == 200, enroll.text
    secret = enroll.json()["device_secret"]
    headers = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": device["id"]},
    )
    assert pulled.status_code == 200, pulled.text
    job = pulled.json()
    assert job["kind"] == "compact_cert"
    assert job["suite_id"] == PACK_ID
    assert job["catalog_id"] == CATALOG_LLAMA_8B


@pytest.mark.asyncio
async def test_path_b_job_refuses_non_lab_device(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json={
            "class_id": "agx-large",
            "host_org_id": str(FYBER_HOST_ORG_ID),
            "serial": "RENTER-AGX-002",
            "lab": False,
            "path_a": {
                "sku": "AGX Orin 64GB",
                "vendor": "NVIDIA",
                "module": "AGX Orin 64GB",
                "intake_result": "accepted",
                "identity": "renter-agx-002",
            },
        },
    )
    assert created.status_code == 201, created.text
    device_id = created.json()["id"]
    refused = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": device_id, "kind": "path_b"},
    )
    assert refused.status_code == 422
    assert refused.json()["detail"] == LAB_ENVELOPE_REQUIRES_LAB


@pytest.mark.asyncio
async def test_failed_first_compact_benchmark_preserves_bronze_enrollment(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json={
            "class_id": "agx-large",
            "host_org_id": str(FYBER_HOST_ORG_ID),
            "serial": "RENTER-AGX-003",
            "lab": False,
            "path_a": {
                "sku": "AGX Orin 64GB",
                "vendor": "NVIDIA",
                "module": "AGX Orin 64GB",
                "intake_result": "accepted",
                "identity": "renter-agx-003",
            },
        },
    )
    assert created.status_code == 201, created.text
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
    assert pulled.json()["kind"] == "compact_cert"
    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{pulled.json()['job_id']}/result",
        headers=headers,
        json={"passed": False, "image_hash": "sha256:fail"},
    )
    assert result.status_code == 200, result.text
    assert result.json()["status"] == JobStatus.FAILED
    status = await http_client.get(
        f"/api/v1/hypermesh/devices/{device['id']}",
        headers=tenant_headers,
    )
    assert status.json()["enrolled"] is True
    assert status.json()["path_b_state"] == "uncertified"
    assert status.json()["last_path_b_at"] is None


@pytest.mark.asyncio
async def test_non_lab_scorecard_does_not_tag_catalog(http_client, tenant_headers):
    created = await http_client.post(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        json={
            "class_id": "agx-large",
            "host_org_id": str(FYBER_HOST_ORG_ID),
            "serial": "RENTER-AGX-004",
            "lab": False,
            "path_a": {
                "sku": "AGX Orin 64GB",
                "vendor": "NVIDIA",
                "module": "AGX Orin 64GB",
                "intake_result": "accepted",
                "identity": "renter-agx-004",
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
    await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{pulled.json()['job_id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": "sha256:host-image"},
    )
    # Without a class envelope, compact-cert must fail closed (not green).
    status = await http_client.get(
        f"/api/v1/hypermesh/devices/{device['id']}",
        headers=tenant_headers,
    )
    assert status.json()["path_b_state"] == "uncertified"
    tagged = await http_client.post(
        "/api/v1/hypermesh/agent/scorecard",
        headers=headers,
        json={
            "device_id": device["id"],
            "catalog_id": CATALOG_LLAMA_8B,
            "image_hash": "sha256:host-image",
            "runtime": "nvidia",
            "prompt_pack": "pack-v1",
            "image_ref": PIN,
            "sample_ms": 800,
            "decode_tok_s": 12.5,
            "sustained": False,
        },
    )
    assert tagged.status_code == 200, tagged.text
    catalog = await http_client.get("/api/v1/hypermesh/catalog", headers=tenant_headers)
    llama = next(row for row in catalog.json() if row["id"] == CATALOG_LLAMA_8B)
    assert llama["certified"] is False
    assert llama["image_ref"] == SEEDED_LLAMA_RUNTIME


@pytest.mark.asyncio
async def test_list_devices_lab_filter(http_client, tenant_headers):
    labs = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"lab": "true"},
    )
    assert labs.status_code == 200
    assert all(row["lab"] is True for row in labs.json())
    assert any(row["id"] == str(FYBER_AGX_DEVICE_ID) for row in labs.json())

    renters = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"lab": "false"},
    )
    assert renters.status_code == 200
    assert all(row["lab"] is False for row in renters.json())
    assert all(row["id"] != str(FYBER_AGX_DEVICE_ID) for row in renters.json())


def test_ready_lab_devices_skips_renter_boxes():
    store = new_seeded_store()
    renter = Device(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        class_id=HardwareClassId.AGX_LARGE,
        host_org_id=FYBER_HOST_ORG_ID,
        serial="RENTER-SKIP",
        path_a=PathAAttest(
            sku="AGX Orin 64GB",
            vendor="NVIDIA",
            module="AGX Orin 64GB",
            intake_result="accepted",
            identity="renter-skip",
        ),
        path_b_state=PathBState.GREEN,
        loaded_instance_state=LoadedInstanceState.NONE,
        enrolled=True,
        lab=False,
        role=PlaneRole.HOST,
        created_at=datetime.now(UTC),
    )
    store.devices_for(MARKETPLACE_TENANT_ID)[renter.id] = renter
    ready = ready_lab_devices(store, MARKETPLACE_TENANT_ID, HardwareClassId.AGX_LARGE)
    assert renter.id not in {row.id for row in ready}
    assert FYBER_AGX_DEVICE_ID in {row.id for row in ready}
