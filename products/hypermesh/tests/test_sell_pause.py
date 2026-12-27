from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID, FYBER_HOST_ORG_ID

from datetime import UTC, datetime, timedelta

import uuid

import pytest

from api.infrastructure.security.tenant_session_jwt import mint_tenant_session_jwt
from hypermesh_service.domain.models import JobKind, JobStatus, SellState
from hypermesh_service.leases import enqueue_sell_pause, enqueue_sell_resume
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import agent_headers, enroll_seed_secret

_UNTIL = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


HOST_SUB = "33333333-3333-3333-3333-333333333333"


def _host_headers(
    *, roles: list[str], host_org_id: uuid.UUID | None = None, sub: str = HOST_SUB
) -> dict[str, str]:
    claims: dict[str, object] = {
        "sub": sub,
        "email": "host@example.com",
        "realm_access": {"roles": roles},
        "groups": roles,
        "scope": "openid",
    }
    if host_org_id is not None:
        claims["host_org_id"] = str(host_org_id)
    token = mint_tenant_session_jwt(
        claims=claims, tenant_id=MARKETPLACE_TENANT_ID, extra_roles=roles
    )
    return {"X-Tenant-ID": str(MARKETPLACE_TENANT_ID), "Authorization": f"Bearer {token}"}


def test_sell_state_enum_is_locked():
    assert set(SellState) == {
        SellState.SELLING,
        SellState.PAUSED,
        SellState.DRAINING,
        SellState.OFF,
        SellState.NA,
    }
    assert [state.value for state in SellState] == [
        "selling",
        "paused",
        "draining",
        "off",
        "n/a",
    ]


def test_enqueue_sell_pause_uses_same_jobs_channel_as_lease_stop():
    store = new_seeded_store()
    first = enqueue_sell_pause(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=FYBER_AGX_DEVICE_ID,
        until=_UNTIL,
    )
    again = enqueue_sell_pause(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=FYBER_AGX_DEVICE_ID,
        until=_UNTIL + timedelta(hours=1),
    )
    assert first.kind is JobKind.SELL_PAUSE
    assert first.kind is not JobKind.PATH_B
    assert first.device_id == FYBER_AGX_DEVICE_ID
    assert first.until == _UNTIL
    assert again.id != first.id
    assert again.until == _UNTIL + timedelta(hours=1)
    assert store.jobs_for(MARKETPLACE_TENANT_ID)[first.id].status is JobStatus.FAILED
    assert enqueue_sell_pause(
        store,
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=FYBER_AGX_DEVICE_ID,
        until=_UNTIL + timedelta(hours=1),
    ).id == again.id
    pulled = store.next_pending_job(MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID)
    assert pulled is not None
    assert pulled.id == again.id
    assert pulled.kind is JobKind.SELL_PAUSE
    agent = pulled.to_agent_job()
    assert agent.kind is JobKind.SELL_PAUSE
    assert agent.device_id == FYBER_AGX_DEVICE_ID
    assert agent.until == _UNTIL + timedelta(hours=1)
    device = store.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert device.sell_state is SellState.NA
    assert device.path_b_state.value == "green"


def test_sell_pause_job_survives_persist_session():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    job = enqueue_sell_pause(
        first,
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=FYBER_AGX_DEVICE_ID,
        until=_UNTIL,
    )
    second = HypermeshStore(session)
    restored = second.jobs_for(MARKETPLACE_TENANT_ID)[job.id]
    assert restored.kind is JobKind.SELL_PAUSE
    assert restored.until == _UNTIL
    assert restored.device_id == FYBER_AGX_DEVICE_ID
    assert second.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID].sell_state is SellState.NA


@pytest.mark.asyncio
async def test_sell_pause_openapi_and_agent_contract(http_client, tenant_headers):
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    schemas = spec.json()["components"]["schemas"]
    assert "sell_pause" in schemas["JobKind"]["enum"]
    assert "path_b" in schemas["JobKind"]["enum"]
    assert schemas["SellState"]["enum"] == [
        "selling",
        "paused",
        "draining",
        "off",
        "n/a",
    ]
    job_props = schemas["AgentJob"]["properties"]
    assert "until" in job_props
    assert "device_id" in job_props
    result_props = schemas["JobResultBody"]["properties"]
    assert "passed" in result_props
    assert "sell_state" in result_props
    assert "until" in result_props
    assert "device_id" in result_props
    assert "sell_state" in schemas["AgentHeartbeatRequest"]["properties"]
    assert "sell_state" in schemas["AgentHeartbeatResponse"]["properties"]
    assert "sell_state" in schemas["HostStatus"]["properties"]

    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "kind": "sell_pause",
            "until": _UNTIL.isoformat().replace("+00:00", "Z"),
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "sell_pause"
    assert created.json()["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert created.json()["until"] is not None

    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=headers,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200
    body = pulled.json()
    assert body["kind"] == "sell_pause"
    assert body["kind"] != "path_b"
    assert body["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert body["until"] is not None
    assert body["job_id"] == created.json()["id"]

    missing = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{body['job_id']}/result",
        headers=headers,
        json={"passed": True},
    )
    assert missing.status_code == 400
    assert "sell_state" in missing.json()["detail"]

    fake_na = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{body['job_id']}/result",
        headers=headers,
        json={"passed": True, "sell_state": "n/a"},
    )
    assert fake_na.status_code == 400

    applied = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{body['job_id']}/result",
        headers=headers,
        json={
            "passed": True,
            "sell_state": "paused",
            "until": _UNTIL.isoformat().replace("+00:00", "Z"),
            "device_id": str(FYBER_AGX_DEVICE_ID),
        },
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["kind"] == "sell_pause"
    assert applied.json()["sell_state"] == "paused"
    assert applied.json()["status"] == JobStatus.PASSED

    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "sell_state": "paused"},
    )
    assert beat.status_code == 200
    assert beat.json()["sell_state"] == "paused"
    assert beat.json()["path_b_state"] == "green"

    portal = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    assert portal.status_code == 200
    agx = next(row for row in portal.json() if row["id"] == str(FYBER_AGX_DEVICE_ID))
    assert agx["sell_state"] == "paused"
    for posture in ("selling", "paused"):
        heartbeat = await http_client.post(
            "/api/v1/hypermesh/agent/heartbeat", headers=headers,
            json={"device_id": str(FYBER_AGX_DEVICE_ID), "sell_state": posture},
        )
        assert heartbeat.status_code == 200
        assert heartbeat.json()["sell_state"] == "selling"
    assert agx["path_b_state"] == "green"


@pytest.mark.asyncio
async def test_path_b_result_does_not_set_sell_state(http_client, tenant_headers):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "path_b"},
    )
    assert job.status_code == 201
    assert job.json()["kind"] == "path_b"

    result = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": True, "image_hash": "img-path-b"},
    )
    assert result.status_code == 200
    assert result.json()["kind"] == "path_b"

    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert beat.status_code == 200
    assert beat.json()["path_b_state"] == "green"
    assert beat.json()["sell_state"] == "n/a"


@pytest.mark.asyncio
async def test_sell_pause_failed_result_records_host_posture(
    http_client, tenant_headers
):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)
    job = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=tenant_headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "sell_pause"},
    )
    failed = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job.json()['id']}/result",
        headers=headers,
        json={"passed": False, "sell_state": "selling"},
    )
    assert failed.status_code == 200, failed.text
    assert failed.json()["status"] == JobStatus.FAILED
    assert failed.json()["sell_state"] == "selling"

    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=headers,
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert beat.json()["sell_state"] == "selling"
    assert beat.json()["path_b_state"] == "green"


def test_sell_resume_is_a_pause_that_ends_now_and_latest_request_wins():
    store = new_seeded_store()
    pause = enqueue_sell_pause(
        store, tenant_id=MARKETPLACE_TENANT_ID, device_id=FYBER_AGX_DEVICE_ID
    )
    resume = enqueue_sell_resume(
        store, tenant_id=MARKETPLACE_TENANT_ID, device_id=FYBER_AGX_DEVICE_ID, now=_UNTIL
    )
    assert resume.id != pause.id
    assert resume.kind is JobKind.SELL_PAUSE
    assert resume.until == _UNTIL
    pulled = store.next_pending_job(MARKETPLACE_TENANT_ID, FYBER_AGX_DEVICE_ID)
    assert pulled is not None and pulled.to_agent_job().until == _UNTIL

    # A later indefinite pause replaces the pending resume.
    again = enqueue_sell_pause(
        store, tenant_id=MARKETPLACE_TENANT_ID, device_id=FYBER_AGX_DEVICE_ID
    )
    assert again.id not in (pause.id, resume.id)
    assert again.until is None
    pending = [
        job
        for job in store.jobs_for(MARKETPLACE_TENANT_ID).values()
        if job.device_id == FYBER_AGX_DEVICE_ID and job.status is JobStatus.PENDING
    ]
    assert len(pending) == 1


@pytest.mark.asyncio
async def test_sell_pause_then_resume_through_jobs_channel(http_client, tenant_headers, host_grants):
    other_sub, other_org = str(uuid.uuid4()), uuid.uuid4()
    host_grants[other_sub] = other_org
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)

    host = _host_headers(roles=["host"], host_org_id=FYBER_HOST_ORG_ID)
    host_grants[HOST_SUB] = FYBER_HOST_ORG_ID

    async def cycle(body: dict, sell_state: str) -> tuple[dict, dict]:
        created = await http_client.post(
            "/api/v1/hypermesh/jobs",
            headers=host if body.get("resume") else tenant_headers,
            json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "sell_pause", **body},
        )
        assert created.status_code == 201, created.text
        pulled = await http_client.get(
            "/api/v1/hypermesh/agent/jobs",
            headers=headers,
            params={"device_id": str(FYBER_AGX_DEVICE_ID)},
        )
        assert pulled.status_code == 200
        result = await http_client.post(
            f"/api/v1/hypermesh/agent/jobs/{pulled.json()['job_id']}/result",
            headers=headers,
            json={
                "passed": True,
                "sell_state": sell_state,
                "device_id": str(FYBER_AGX_DEVICE_ID),
            },
        )
        assert result.status_code == 200, result.text
        return pulled.json(), result.json()

    job, paused = await cycle({}, "paused")
    assert job["until"] is None
    assert paused["sell_state"] == "paused"

    before = datetime.now(UTC)
    job, resumed = await cycle({"resume": True}, "selling")
    assert job["kind"] == "sell_pause"
    assert job["until"] is not None
    until = datetime.fromisoformat(job["until"].replace("Z", "+00:00"))
    assert before - timedelta(seconds=1) <= until <= datetime.now(UTC)
    assert resumed["sell_state"] == "selling"

    portal = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    agx = next(row for row in portal.json() if row["id"] == str(FYBER_AGX_DEVICE_ID))
    assert agx["sell_state"] == "selling"

    for bad in (
        {"kind": "sell_pause", "resume": True, "until": _UNTIL.isoformat().replace("+00:00", "Z")},
        {"kind": "path_b", "resume": True},
    ):
        rejected = await http_client.post(
            "/api/v1/hypermesh/jobs",
            headers=host,
            json={"device_id": str(FYBER_AGX_DEVICE_ID), **bad},
        )
        assert rejected.status_code == 422, rejected.text

    for headers, why in (
        (_host_headers(roles=["renter"], sub=str(uuid.uuid4())), "renter session"),
        (_host_headers(roles=["host"], host_org_id=other_org, sub=other_sub), "other host organization"),
        (_host_headers(roles=["host"], sub=str(uuid.uuid4())), "host session without an organization"),
    ):
        refused = await http_client.post(
            "/api/v1/hypermesh/jobs",
            headers=headers,
            json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "sell_pause", "resume": True},
        )
        assert refused.status_code in (401, 403), (why, refused.text)


@pytest.mark.asyncio
async def test_late_result_for_replaced_sell_request_is_ignored(http_client, tenant_headers, host_grants):
    secret = await enroll_seed_secret(http_client, tenant_headers)
    headers = agent_headers(tenant_headers, secret)

    host = _host_headers(roles=["host"], host_org_id=FYBER_HOST_ORG_ID)
    host_grants[HOST_SUB] = FYBER_HOST_ORG_ID

    async def request(body: dict) -> None:
        created = await http_client.post(
            "/api/v1/hypermesh/jobs",
            headers=host if body.get("resume") else tenant_headers,
            json={"device_id": str(FYBER_AGX_DEVICE_ID), "kind": "sell_pause", **body},
        )
        assert created.status_code == 201, created.text

    async def pull() -> dict:
        pulled = await http_client.get(
            "/api/v1/hypermesh/agent/jobs",
            headers=headers,
            params={"device_id": str(FYBER_AGX_DEVICE_ID)},
        )
        assert pulled.status_code == 200
        return pulled.json()

    async def report(job: dict, sell_state: str) -> dict:
        result = await http_client.post(
            f"/api/v1/hypermesh/agent/jobs/{job['job_id']}/result",
            headers=headers,
            json={"passed": True, "sell_state": sell_state, "device_id": str(FYBER_AGX_DEVICE_ID)},
        )
        assert result.status_code == 200, result.text
        return result.json()

    await request({})
    stale = await pull()
    # The owner resumes while the Host still holds the pause.
    await request({"resume": True})
    resume = await pull()
    assert resume["job_id"] != stale["job_id"]
    assert resume["until"] is not None
    await report(resume, "selling")
    late = await report(stale, "paused")
    assert late["status"] == "failed"
    assert late["sell_state"] != "paused"

    portal = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    agx = next(row for row in portal.json() if row["id"] == str(FYBER_AGX_DEVICE_ID))
    assert agx["sell_state"] == "selling"
