from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID
"""T1 Path B / AGX bench reads. Measurement numbers come only from stored results."""


import uuid

import pytest

from hypermesh_service.domain.models import JobKind, JobStatus, PathBState
from hypermesh_service.path_b_reads import RAW_OPS_DUMP_KEYS

from conftest import agent_headers, enroll_seed_secret, tenant_session_headers

DEVICE_RUNS = f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/certification/runs"
RUN_BY_ID = "/api/v1/hypermesh/certification/runs/{run_id}"
MEASURED_FIELDS = ("tokens_per_sec", "power_w", "thermal_c")


def _assert_no_raw_ops_dump(payload: object) -> None:
    if isinstance(payload, dict):
        lowered = {str(key).lower() for key in payload}
        assert lowered.isdisjoint({key.lower() for key in RAW_OPS_DUMP_KEYS})
        for value in payload.values():
            _assert_no_raw_ops_dump(value)
        return
    if isinstance(payload, list):
        for item in payload:
            _assert_no_raw_ops_dump(item)


def _assert_measurements_null(run: dict) -> None:
    for field in MEASURED_FIELDS:
        assert field in run
        assert run[field] is None


@pytest.mark.asyncio
async def test_seed_agx_lists_empty_runs_and_wires_path_b_state(
    http_client, tenant_headers
):
    missing = await http_client.get(DEVICE_RUNS)
    assert missing.status_code == 400
    assert missing.json()["detail"] == "X-Tenant-ID header is required"

    resp = await http_client.get(DEVICE_RUNS, headers=tenant_headers)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert body["class_id"] == "agx-large"
    assert body["path_b_state"] == PathBState.GREEN
    assert body["last_path_b_at"] is not None
    assert body["runs"] == []
    _assert_no_raw_ops_dump(body)


@pytest.mark.asyncio
async def test_unknown_device_and_run_are_404(http_client, tenant_headers):
    missing_device = await http_client.get(
        f"/api/v1/hypermesh/devices/{uuid.uuid4()}/certification/runs",
        headers=tenant_headers,
    )
    assert missing_device.status_code == 404

    missing_run = await http_client.get(
        RUN_BY_ID.format(run_id=uuid.uuid4()),
        headers=tenant_headers,
    )
    assert missing_run.status_code == 404
    assert missing_run.json()["detail"] == "Certification run not found"


@pytest.mark.asyncio
async def test_path_b_job_projects_as_run_with_null_measurements(
    http_client, tenant_headers, tenant_a, host_grants
):
    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    assert created.status_code == 201, created.text
    job = created.json()
    run_id = job["id"]

    listed = await http_client.get(DEVICE_RUNS, headers=tenant_headers)
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert len(body["runs"]) == 1
    run = body["runs"][0]
    assert run["run_id"] == run_id
    assert run["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert run["class_id"] == "agx-large"
    assert run["suite_id"] == "thin-v1"
    assert run["status"] == JobStatus.PENDING
    assert run["path_b_state"] == PathBState.GREEN
    assert run["completed_at"] is None
    _assert_measurements_null(run)
    _assert_no_raw_ops_dump(body)

    fetched = await http_client.get(
        RUN_BY_ID.format(run_id=run_id), headers=tenant_headers
    )
    assert fetched.status_code == 200, fetched.text
    assert fetched.json() == run
    peer = str(uuid.uuid4())
    host_grants[peer] = uuid.uuid4()
    peer_response = await http_client.get(
        RUN_BY_ID.format(run_id=run_id), headers=tenant_session_headers(tenant_a, sub=peer)
    )
    assert peer_response.status_code == 404
    assert peer_response.json() == {"detail": "Certification run not found"}


@pytest.mark.asyncio
async def test_path_b_result_updates_status_and_keeps_measurements_null(
    http_client, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    run_id = created.json()["id"]
    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{run_id}/result",
        headers=agent_headers(tenant_headers, secret),
        json={"passed": True, "image_hash": "sha256:host-os-telem"},
    )
    assert result.status_code == 200, result.text

    fetched = await http_client.get(
        RUN_BY_ID.format(run_id=run_id), headers=tenant_headers
    )
    assert fetched.status_code == 200, fetched.text
    run = fetched.json()
    assert run["status"] == JobStatus.PASSED
    assert run["path_b_state"] == PathBState.GREEN
    assert run["completed_at"] is not None
    _assert_measurements_null(run)
    _assert_no_raw_ops_dump(run)
    assert "image_hash" not in run


@pytest.mark.asyncio
async def test_failed_run_is_visible_without_suspending_host_or_exposing_other_jobs(
    http_client, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    failed = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    fail_id = failed.json()["id"]
    posted = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{fail_id}/result",
        headers=agent_headers(tenant_headers, secret),
        json={"passed": False, "image_hash": "sha256:fail"},
    )
    assert posted.status_code == 200, posted.text

    other = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "instance_check"},
    )
    assert other.status_code == 201, other.text
    assert other.json()["kind"] == JobKind.INSTANCE_CHECK

    listed = await http_client.get(DEVICE_RUNS, headers=tenant_headers)
    body = listed.json()
    assert body["path_b_state"] == PathBState.GREEN
    assert [row["run_id"] for row in body["runs"]] == [fail_id]
    assert body["runs"][0]["status"] == JobStatus.FAILED
    assert body["runs"][0]["path_b_state"] == PathBState.SUSPENDED
    _assert_measurements_null(body["runs"][0])

    hidden = await http_client.get(
        RUN_BY_ID.format(run_id=other.json()["id"]),
        headers=tenant_headers,
    )
    assert hidden.status_code == 404


@pytest.mark.asyncio
async def test_heartbeat_thermal_is_not_copied_onto_bench_run(
    http_client, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent_headers(tenant_headers, secret),
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "thermal_c": 61.5,
            "uptime_s": 120,
        },
    )
    assert beat.status_code == 200, beat.text

    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    run_id = created.json()["id"]
    fetched = await http_client.get(
        RUN_BY_ID.format(run_id=run_id), headers=tenant_headers
    )
    run = fetched.json()
    assert run["thermal_c"] is None
    assert run["power_w"] is None
    assert run["tokens_per_sec"] is None

    device = await http_client.get(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}",
        headers=tenant_headers,
    )
    assert device.json()["last_thermal_c"] == 61.5


@pytest.mark.asyncio
async def test_path_b_reads_are_tenant_scoped(http_client, tenant_headers, tenant_b):
    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    run_id = created.json()["id"]
    other = tenant_session_headers(tenant_b)

    listed = await http_client.get(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}/certification/runs",
        headers=other,
    )
    assert listed.status_code == 404

    fetched = await http_client.get(RUN_BY_ID.format(run_id=run_id), headers=other)
    assert fetched.status_code == 404


@pytest.mark.asyncio
async def test_t3_path_b_routes_are_not_built(http_client, tenant_headers):
    summary = await http_client.get(
        "/api/v1/hypermesh/classes/agx-large/path-b/summary",
        headers=tenant_headers,
    )
    compare = await http_client.get(
        "/api/v1/hypermesh/path-b/compare",
        headers=tenant_headers,
    )
    assert summary.status_code == 404
    assert compare.status_code == 404


@pytest.mark.asyncio
async def test_path_b_read_openapi_schema_has_no_raw_ops_dumps(http_client):
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    schemas = spec.json()["components"]["schemas"]
    run_props = schemas["PathBRun"]["properties"]
    list_props = schemas["PathBDeviceRuns"]["properties"]
    for field in MEASURED_FIELDS:
        assert field in run_props
    assert "runs" in list_props
    assert "path_b_state" in list_props
    _assert_no_raw_ops_dump(run_props)
    _assert_no_raw_ops_dump(list_props)


def test_host_certification_schema_preserves_client_fields():
    from hypermesh_service.domain.models import PathBDeviceRuns, PathBRun

    history = PathBDeviceRuns.model_json_schema()
    assert history["title"] == "Host certification history"
    assert history["properties"]["path_b_state"]["title"] == "Host certification status"
    assert history["properties"]["last_path_b_at"]["title"] == "Last Host certification time"
    assert PathBRun.model_json_schema()["title"] == "Host certification run"
