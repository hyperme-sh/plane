"""Network-admin health contract against isolated owner PostgreSQL."""

from datetime import UTC, datetime, timedelta
import uuid

from fastapi import HTTPException
from sqlalchemy import text

from hypermesh_service import network_health as health
from hypermesh_service.models import (
    HypermeshDevice, HypermeshDeviceHealth, HypermeshGateway,
    HypermeshGatewayMetric, HypermeshLease,
)
from test_host_registration_postgres import account, plane
from test_lab_hosts_postgres import admin_headers

PATH = "/api/v1/hypermesh/networks/hyperme.sh/health"


async def test_network_health_scope_freshness_and_partial_failure(plane, monkeypatch):
    client, maker = plane
    admin = await account(maker)
    foreign = await account(maker)
    tenant = admin["tenant_id"]
    monkeypatch.setenv("HYPERMESH_NETWORK_ID", "hyperme.sh")
    client._transport.app.include_router(health.router, prefix="/api/v1")
    calls = []
    denied = False

    async def authority(request, scoped_tenant, subject, *, network):
        calls.append((scoped_tenant, subject, network))
        if denied:
            raise HTTPException(403, "Authority revoked")
        assert (scoped_tenant, subject, network) == (tenant, admin["subject"], "hyperme.sh")

    def refuse_reads():
        raise AssertionError("Unauthorized request opened a database session")

    monkeypatch.setattr(health, "require_current_network_operator", authority)
    monkeypatch.setattr(health, "get_session_maker", refuse_reads)
    headers = admin_headers(admin)
    assert (await client.get(PATH.replace("hyperme.sh", "other.example"), headers=headers)).status_code == 403
    assert (await client.get(PATH, headers=headers | {"X-Tenant-ID": str(foreign["tenant_id"])})).status_code == 403
    assert calls == []
    denied = True
    assert (await client.get(PATH, headers=headers)).status_code == 403
    denied = False
    monkeypatch.setattr(health, "get_session_maker", lambda: maker)

    now = datetime.now(UTC)
    old = now - timedelta(hours=1)
    active, unreachable, stale, unknown, sibling = (uuid.uuid4() for _ in range(5))
    async with maker() as session, session.begin():
        for identifier, person, heartbeat in (
            (active, admin, now), (unreachable, admin, now), (stale, admin, old),
            (unknown, admin, None), (sibling, foreign, now),
        ):
            session.add(HypermeshDevice(
                id=identifier, tenant_id=person["tenant_id"], host_org_id=person["org_id"],
                class_id="agx-large", serial=str(identifier), path_a={},
                created_at=now, enrolled=True, host_type="model", last_heartbeat_at=heartbeat,
                path_b_state="uncertified", loaded_instance_state="none",
            ))
        await session.flush()
        session.add(HypermeshDeviceHealth(
            device_id=unreachable, tenant_id=tenant, received_at=now, last_sync_error_class="network",
        ))
        for scope, observation in ((tenant, now), (tenant, old), (tenant, None), (foreign["tenant_id"], now)):
            gateway = uuid.uuid4()
            session.add(HypermeshGateway(id=gateway, tenant_id=scope, name=str(gateway), created_at=now))
            if observation is not None:
                session.add(HypermeshGatewayMetric(tenant_id=scope, gateway_id=gateway, recorded_at=observation))
        for scope, status in ((tenant, "active"), (tenant, "suspended"), (foreign["tenant_id"], "active")):
            session.add(HypermeshLease(
                id=uuid.uuid4(), tenant_id=scope, renter_user_id=uuid.uuid4(), kind="p1_hardware",
                status=status, class_id="agx-large", reserved_hours=1, created_at=now,
            ))

    response = await client.get(PATH, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    result = response.json()
    assert result["tenant_id"] == str(tenant)
    assert datetime.fromisoformat(result["as_of"]) >= now
    data = result["sources"]
    for source in data.values():
        assert source["status"] == "available" and source["read_at"]
    assert {key: data["hosts"]["data"][key] for key in ("total", "active", "unreachable", "stale", "unknown")} == {
        "total": 4, "active": 1, "unreachable": 1, "stale": 1, "unknown": 1,
    }
    assert data["hosts"]["data"]["active_model_hosts"] == 1
    assert {key: data["gateways"]["data"][key] for key in ("total", "reachable", "stale", "unknown")} == {
        "total": 3, "reachable": 1, "stale": 1, "unknown": 1,
    }
    assert data["leases"]["data"] == {"active": 1, "starting": 0, "suspended": 1}
    assert all(str(identifier) not in response.text for identifier in (active, unreachable, sibling))

    async def gateways(session, tenant, now):
        await session.execute(text("SELECT * FROM missing_fixture_source"))

    monkeypatch.setattr(health, "gateways", gateways)
    partial = await client.get(PATH, headers=headers)
    assert partial.status_code == 200, partial.text
    sources = partial.json()["sources"]
    assert sources["gateways"] == {"status": "unavailable", "read_at": None, "data": None}
    assert sources["hosts"]["data"] == data["hosts"]["data"]
    assert sources["leases"]["data"] == data["leases"]["data"]
