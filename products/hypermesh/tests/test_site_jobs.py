from __future__ import annotations
from host_fixture import FYBER_AGX_DEVICE_ID

import uuid
from datetime import UTC, datetime

import pytest

from hypermesh_service.domain.models import (
    JobKind,
    JobStatus,
    Lease,
    LeaseKind,
    LeaseStatus,
    SellState,
)
from hypermesh_service.persist import MemoryPersistSession
from hypermesh_service.seed import (MARKETPLACE_TENANT_ID)
from hypermesh_service.site_auth import INVALID_SITE_TOKEN, SITE_TOKEN_REQUIRED
from hypermesh_service.site_jobs import DEVICE_NOT_IN_SITE, LEASE_ID_REQUIRED
from hypermesh_service.store import HypermeshStore, new_seeded_store
from conftest import agent_headers, as_operator, enroll_seed_secret, internal_settle_headers

SITE_ID = "net-tn-cottage"
OTHER_SITE = "net-tn-other"
_UNTIL = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)


async def _mint_site(http_client, tenant_headers, site_id: str = SITE_ID) -> str:
    minted = await http_client.post(
        "/api/v1/hypermesh/site-tokens",
        headers=tenant_headers,
        json={"site_id": site_id, "name": "cottage edge"},
    )
    assert minted.status_code == 201, minted.text
    return minted.json()["token"]


def _site_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def _bind_seed(http_client, tenant_headers, site_id: str = SITE_ID) -> None:
    bound = await http_client.patch(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}",
        headers=tenant_headers,
        json={"site_id": site_id},
    )
    assert bound.status_code == 200, bound.text
    assert bound.json()["site_id"] == site_id


def _live_lease(store, *, device_id=FYBER_AGX_DEVICE_ID) -> Lease:
    lease = Lease(
        id=uuid.uuid4(),
        tenant_id=MARKETPLACE_TENANT_ID,
        kind=LeaseKind.P2_LOADED_MODEL,
        status=LeaseStatus.ACTIVE,
        renter_user_id=uuid.uuid4(),
        class_id="agx-large",
        catalog_id="llama-3.1-8b-q4",
        device_id=device_id,
        reserved_hours=1,
        created_at=datetime.now(UTC),
    )
    store.leases_for(MARKETPLACE_TENANT_ID)[lease.id] = lease
    return lease


@pytest.mark.asyncio
async def test_openapi_site_jobs_kinds_and_security(http_client):
    spec = await http_client.get("/openapi.json")
    assert spec.status_code == 200
    paths = spec.json()["paths"]
    assert "/api/v1/hypermesh/site/jobs" in paths
    assert "post" in paths["/api/v1/hypermesh/site/jobs"]
    assert "/api/v1/hypermesh/site/jobs/{job_id}" in paths
    assert "get" in paths["/api/v1/hypermesh/site/jobs/{job_id}"]
    assert "/api/v1/hypermesh/site/devices/{device_id}" in paths
    assert "get" in paths["/api/v1/hypermesh/site/devices/{device_id}"]
    schemas = spec.json()["components"]["schemas"]
    assert "sell_state" in schemas["SiteHostPosture"]["properties"]
    assert schemas["SellState"]["enum"] == [
        "selling",
        "paused",
        "draining",
        "off",
        "n/a",
    ]
    create = spec.json()["components"]["schemas"]["SiteJobCreate"]
    kind = create["properties"]["kind"]
    allowed = kind.get("enum") or kind.get("anyOf") or []
    blob = str(kind)
    assert "lease_stop" in blob
    assert "sell_pause" in blob
    assert "path_b" not in blob
    assert allowed == [] or "path_b" not in str(allowed)
    schemes = spec.json()["components"]["securitySchemes"]
    assert "SiteMachineToken" in schemes
    desc = spec.json()["info"]["description"]
    assert "Hypermesh" in desc
    assert "Hyperme.sh" in desc or "hyperme.sh" in desc.lower()


@pytest.mark.asyncio
async def test_site_job_auth_rejects_missing_and_wrong_credentials(
    http_client, tenant_headers
):
    await _bind_seed(http_client, tenant_headers)
    body = {"kind": "sell_pause", "device_id": str(FYBER_AGX_DEVICE_ID)}
    missing = await http_client.post("/api/v1/hypermesh/site/jobs", json=body)
    assert missing.status_code == 401
    assert missing.json()["detail"] == SITE_TOKEN_REQUIRED

    garbage = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers={"Authorization": "Bearer not-a-site-token"},
        json=body,
    )
    assert garbage.status_code == 401
    assert garbage.json()["detail"] == INVALID_SITE_TOKEN

    secret = await enroll_seed_secret(http_client, tenant_headers)
    host = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers={"Authorization": f"Bearer {secret}"},
        json=body,
    )
    assert host.status_code == 401

    issued = await http_client.post(
        "/api/v1/hypermesh/internal/gateways",
        headers=internal_settle_headers(MARKETPLACE_TENANT_ID),
        params={"name": "site-job-auth-gateway"},
    )
    assert issued.status_code == 201, issued.text
    gateway_secret = issued.json()["service_secret"]
    assert gateway_secret.startswith("hm_gw_")
    gateway = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers={"Authorization": f"Bearer {gateway_secret}"},
        json=body,
    )
    assert gateway.status_code == 401

    get_missing = await http_client.get(f"/api/v1/hypermesh/site/jobs/{uuid.uuid4()}")
    assert get_missing.status_code == 401

    posture_missing = await http_client.get(
        f"/api/v1/hypermesh/site/devices/{FYBER_AGX_DEVICE_ID}"
    )
    assert posture_missing.status_code == 401
    assert posture_missing.json()["detail"] == SITE_TOKEN_REQUIRED


@pytest.mark.asyncio
async def test_site_token_reads_human_sell_pause_and_host_result(
    http_client, tenant_headers
):
    token = await _mint_site(http_client, tenant_headers)
    await _bind_seed(http_client, tenant_headers)
    headers = _site_headers(token)
    until = _UNTIL.isoformat().replace("+00:00", "Z")
    body = {"kind": "sell_pause", "device_id": str(FYBER_AGX_DEVICE_ID), "until": until}
    refused = await http_client.post("/api/v1/hypermesh/site/jobs", headers=headers, json=body)
    assert refused.status_code == 403, refused.text
    created = await http_client.post("/api/v1/hypermesh/jobs", headers=as_operator(tenant_headers), json=body)
    assert created.status_code == 201, created.text
    job_id = created.json()["id"]

    pending = await http_client.get(f"/api/v1/hypermesh/site/jobs/{job_id}", headers=headers)
    assert pending.status_code == 200
    assert pending.json()["status"] == "pending"
    assert pending.json()["passed"] is None

    secret = await enroll_seed_secret(http_client, tenant_headers)
    agent = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=agent,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200
    assert pulled.json()["job_id"] == job_id
    assert pulled.json()["kind"] == "sell_pause"

    applied = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job_id}/result",
        headers=agent,
        json={
            "passed": True,
            "sell_state": "paused",
            "until": until,
            "device_id": str(FYBER_AGX_DEVICE_ID),
        },
    )
    assert applied.status_code == 200, applied.text
    assert applied.json()["sell_state"] == "paused"

    done = await http_client.get(f"/api/v1/hypermesh/site/jobs/{job_id}", headers=headers)
    assert done.status_code == 200, done.text
    result = done.json()
    assert result["status"] == JobStatus.PASSED
    assert result["passed"] is True
    assert result["sell_state"] == SellState.PAUSED
    assert result["sell_state"] != "n/a"

    live = await http_client.get(
        f"/api/v1/hypermesh/site/devices/{FYBER_AGX_DEVICE_ID}",
        headers=headers,
    )
    assert live.status_code == 200
    assert live.json()["sell_state"] == SellState.PAUSED


@pytest.mark.asyncio
async def test_lease_stop_enqueue_and_host_result(
    http_client, tenant_headers, app
):
    token = await _mint_site(http_client, tenant_headers)
    await _bind_seed(http_client, tenant_headers)
    lease = _live_lease(app.state.hm_store)
    headers = _site_headers(token)
    created = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=headers,
        json={
            "kind": "lease_stop",
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "lease_id": str(lease.id),
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["kind"] == "lease_stop"
    assert created.json()["lease_id"] == str(lease.id)
    assert created.json()["status"] == "pending"
    job_id = created.json()["job_id"]

    secret = await enroll_seed_secret(http_client, tenant_headers)
    agent = agent_headers(tenant_headers, secret)
    pulled = await http_client.get(
        "/api/v1/hypermesh/agent/jobs",
        headers=agent,
        params={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert pulled.status_code == 200
    assert pulled.json()["kind"] == "lease_stop"
    assert pulled.json()["lease_id"] == str(lease.id)

    reported = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job_id}/result",
        headers=agent,
        json={"passed": True},
    )
    assert reported.status_code == 200, reported.text

    done = await http_client.get(f"/api/v1/hypermesh/site/jobs/{job_id}", headers=headers)
    assert done.json()["passed"] is True
    assert done.json()["status"] == "passed"
    assert done.json()["kind"] == "lease_stop"


@pytest.mark.asyncio
async def test_wrong_site_and_unbound_device_are_404(
    http_client, tenant_headers
):
    cottage = await _mint_site(http_client, tenant_headers, SITE_ID)
    other = await _mint_site(http_client, tenant_headers, OTHER_SITE)
    await _bind_seed(http_client, tenant_headers, SITE_ID)
    body = {"kind": "sell_pause", "device_id": str(FYBER_AGX_DEVICE_ID)}

    cross = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=_site_headers(other),
        json=body,
    )
    assert cross.status_code == 404
    assert cross.json()["detail"] == DEVICE_NOT_IN_SITE

    mismatch = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=_site_headers(cottage),
        json={**body, "site_id": OTHER_SITE},
    )
    assert mismatch.status_code == 401
    assert mismatch.json()["detail"] == INVALID_SITE_TOKEN

    created = await http_client.post(
        "/api/v1/hypermesh/jobs",
        headers=as_operator(tenant_headers),
        json=body,
    )
    assert created.status_code == 201
    job_id = created.json()["id"]
    stolen = await http_client.get(
        f"/api/v1/hypermesh/site/jobs/{job_id}",
        headers=_site_headers(other),
    )
    assert stolen.status_code == 404

    unbound = await http_client.patch(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}",
        headers=tenant_headers,
        json={"site_id": None},
    )
    assert unbound.status_code == 200
    assert unbound.json()["site_id"] is None
    after = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=_site_headers(cottage),
        json=body,
    )
    assert after.status_code == 404


@pytest.mark.asyncio
async def test_site_jobs_reject_path_b_and_lease_stop_without_lease_id(
    http_client, tenant_headers
):
    token = await _mint_site(http_client, tenant_headers)
    await _bind_seed(http_client, tenant_headers)
    headers = _site_headers(token)
    path_b = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=headers,
        json={"kind": "path_b", "device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert path_b.status_code == 422

    missing = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=headers,
        json={"kind": "lease_stop", "device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert missing.status_code == 422
    assert LEASE_ID_REQUIRED in str(missing.json())

    empty = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=headers,
        json={
            "kind": "lease_stop",
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "lease_id": "",
        },
    )
    assert empty.status_code == 422
    assert LEASE_ID_REQUIRED in str(empty.json())


@pytest.mark.asyncio
async def test_lease_stop_requires_explicit_lease_id_when_device_has_many(
    http_client, tenant_headers, app
):
    token = await _mint_site(http_client, tenant_headers)
    await _bind_seed(http_client, tenant_headers)
    first = _live_lease(app.state.hm_store)
    second = _live_lease(app.state.hm_store)
    headers = _site_headers(token)

    omitted = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=headers,
        json={"kind": "lease_stop", "device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert omitted.status_code == 422
    assert LEASE_ID_REQUIRED in str(omitted.json())

    created = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=headers,
        json={
            "kind": "lease_stop",
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "lease_id": str(second.id),
        },
    )
    assert created.status_code == 201, created.text
    assert created.json()["lease_id"] == str(second.id)
    assert created.json()["lease_id"] != str(first.id)
    job_id = created.json()["job_id"]

    jobs = list(app.state.hm_store.jobs_for(MARKETPLACE_TENANT_ID).values())
    stops = [job for job in jobs if job.kind is JobKind.LEASE_STOP]
    assert len(stops) == 1
    assert stops[0].id == uuid.UUID(job_id)
    assert stops[0].lease_id == second.id
    assert all(job.lease_id != first.id for job in stops)


def test_site_id_bind_and_job_survive_persist_session():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    device = first.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    first.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={"site_id": SITE_ID}
    )
    from hypermesh_service.leases import enqueue_sell_pause

    job = enqueue_sell_pause(
        first,
        tenant_id=MARKETPLACE_TENANT_ID,
        device_id=FYBER_AGX_DEVICE_ID,
        until=_UNTIL,
    )
    second = HypermeshStore(session)
    restored = second.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert restored.site_id == SITE_ID
    assert second.jobs_for(MARKETPLACE_TENANT_ID)[job.id].kind is JobKind.SELL_PAUSE
    assert second.jobs_for(MARKETPLACE_TENANT_ID)[job.id].until == _UNTIL


@pytest.mark.asyncio
async def test_site_device_sell_state_follows_heartbeat_and_sell_pause(
    http_client, tenant_headers
):
    token = await _mint_site(http_client, tenant_headers)
    await _bind_seed(http_client, tenant_headers)
    headers = _site_headers(token)
    path = f"/api/v1/hypermesh/site/devices/{FYBER_AGX_DEVICE_ID}"

    before = await http_client.get(path, headers=headers)
    assert before.status_code == 200, before.text
    assert before.json()["device_id"] == str(FYBER_AGX_DEVICE_ID)
    assert before.json()["site_id"] == SITE_ID
    assert before.json()["sell_state"] == SellState.NA
    assert before.json()["sell_state"] != "green"

    secret = await enroll_seed_secret(http_client, tenant_headers)
    agent = agent_headers(tenant_headers, secret)
    beat = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "sell_state": "paused"},
    )
    assert beat.status_code == 200
    assert beat.json()["sell_state"] == "paused"
    assert beat.json()["path_b_state"] == "green"

    live = await http_client.get(path, headers=headers)
    assert live.status_code == 200
    assert live.json()["sell_state"] == SellState.PAUSED
    assert live.json()["last_heartbeat_at"] is not None

    omit = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent,
        json={"device_id": str(FYBER_AGX_DEVICE_ID)},
    )
    assert omit.status_code == 200
    assert omit.json()["sell_state"] == "paused"
    kept = await http_client.get(path, headers=headers)
    assert kept.json()["sell_state"] == SellState.PAUSED

    resume = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "sell_state": "selling"},
    )
    assert resume.status_code == 200
    after_until = await http_client.get(path, headers=headers)
    assert after_until.json()["sell_state"] == SellState.SELLING

    portal = await http_client.get(
        "/api/v1/hypermesh/devices",
        headers=tenant_headers,
        params={"view": "portal"},
    )
    assert portal.status_code == 200
    agx = next(row for row in portal.json() if row["id"] == str(FYBER_AGX_DEVICE_ID))
    assert agx["sell_state"] == "selling"
    assert agx["path_b_state"] == "green"


@pytest.mark.asyncio
async def test_lease_stop_result_does_not_set_site_sell_state(
    http_client, tenant_headers, app
):
    token = await _mint_site(http_client, tenant_headers)
    await _bind_seed(http_client, tenant_headers)
    lease = _live_lease(app.state.hm_store)
    headers = _site_headers(token)
    secret = await enroll_seed_secret(http_client, tenant_headers)
    agent = agent_headers(tenant_headers, secret)

    paused = await http_client.post(
        "/api/v1/hypermesh/agent/heartbeat",
        headers=agent,
        json={"device_id": str(FYBER_AGX_DEVICE_ID), "sell_state": "paused"},
    )
    assert paused.status_code == 200

    created = await http_client.post(
        "/api/v1/hypermesh/site/jobs",
        headers=headers,
        json={
            "kind": "lease_stop",
            "device_id": str(FYBER_AGX_DEVICE_ID),
            "lease_id": str(lease.id),
        },
    )
    assert created.status_code == 201
    job_id = created.json()["job_id"]
    reported = await http_client.post(
        f"/api/v1/hypermesh/agent/jobs/{job_id}/result",
        headers=agent,
        json={"passed": True},
    )
    assert reported.status_code == 200
    done = await http_client.get(f"/api/v1/hypermesh/site/jobs/{job_id}", headers=headers)
    assert done.json()["passed"] is True
    assert done.json()["sell_state"] is None

    live = await http_client.get(
        f"/api/v1/hypermesh/site/devices/{FYBER_AGX_DEVICE_ID}",
        headers=headers,
    )
    assert live.json()["sell_state"] == SellState.PAUSED


@pytest.mark.asyncio
async def test_site_device_posture_wrong_site_and_unbound_are_404(
    http_client, tenant_headers
):
    cottage = await _mint_site(http_client, tenant_headers, SITE_ID)
    other = await _mint_site(http_client, tenant_headers, OTHER_SITE)
    await _bind_seed(http_client, tenant_headers, SITE_ID)
    path = f"/api/v1/hypermesh/site/devices/{FYBER_AGX_DEVICE_ID}"

    cross = await http_client.get(path, headers=_site_headers(other))
    assert cross.status_code == 404
    assert cross.json()["detail"] == DEVICE_NOT_IN_SITE

    ok = await http_client.get(path, headers=_site_headers(cottage))
    assert ok.status_code == 200
    assert ok.json()["sell_state"] == SellState.NA

    unbound = await http_client.patch(
        f"/api/v1/hypermesh/devices/{FYBER_AGX_DEVICE_ID}",
        headers=tenant_headers,
        json={"site_id": None},
    )
    assert unbound.status_code == 200
    after = await http_client.get(path, headers=_site_headers(cottage))
    assert after.status_code == 404


def test_heartbeat_sell_state_survives_persist_session():
    session = MemoryPersistSession()
    first = new_seeded_store(session)
    device = first.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    first.devices_for(MARKETPLACE_TENANT_ID)[device.id] = device.model_copy(
        update={
            "site_id": SITE_ID,
            "sell_state": SellState.PAUSED,
            "last_heartbeat_at": _UNTIL,
        }
    )
    second = HypermeshStore(session)
    restored = second.devices_for(MARKETPLACE_TENANT_ID)[FYBER_AGX_DEVICE_ID]
    assert restored.sell_state is SellState.PAUSED
    assert restored.site_id == SITE_ID
    assert restored.last_heartbeat_at == _UNTIL
