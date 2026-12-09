"""Lease health HTTP contract with isolated PostgreSQL data and bound sessions."""

import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import update

from conftest import internal_settle_headers
from controlplane_tenancy import db_session
from controlplane_tenancy.tenant_guc import set_current_tenant_id_guc
from hypermesh_service import lease_health as health
from hypermesh_service.device_access import session_host_org
from hypermesh_service.models import (
    HypermeshDevice, HypermeshGatewayMetric, HypermeshLease, HypermeshRevokedTicket, HypermeshTicket,
)
from test_host_registration_postgres import account, headers, plane
from test_renter_key_lease import _exchange_headers

BASE = "/api/v1/hypermesh/networks/hyperme.sh/leases"


async def test_lease_health_roles_scope_expiry_and_telemetry(plane, monkeypatch):
    client, maker = plane
    app = client._transport.app
    app.include_router(health.router, prefix="/api/v1")

    @app.middleware("http")
    async def use_test_session(request, call_next):
        async with maker() as session:
            await set_current_tenant_id_guc(session, uuid.UUID(request.headers["X-Tenant-ID"]))
            token = db_session.set_db_session(session)
            try:
                return await call_next(request)
            finally:
                db_session.reset_db_session(token)

    monkeypatch.setattr(db_session, "get_session_maker", lambda: maker)
    monkeypatch.setattr("hypermesh_service.device_access.session_host_org", session_host_org)
    monkeypatch.setenv("HYPERMESH_NETWORK_ID", "hyperme.sh")
    monkeypatch.delenv("USER_SCOPED_AUTHORITY_REQUIRED", raising=False)
    renter = await account(maker)
    tenant = renter["tenant_id"]
    leaser = await account(maker, tenant_id=tenant)
    stranger = await account(maker, tenant_id=tenant)
    foreign = await account(maker)
    now = datetime.now(UTC)
    started = now - timedelta(minutes=10)
    leased, other, device, gateway, wrong_gateway = (uuid.uuid4() for _ in range(5))
    path = f"{BASE}/{leased}/health"
    async with maker() as session, session.begin():
        session.add(HypermeshDevice(
            id=device, tenant_id=tenant, host_org_id=leaser["org_id"], class_id="agx-large",
            serial=str(device), path_a={}, created_at=started, enrolled=True,
            last_heartbeat_at=started, path_b_state="uncertified", loaded_instance_state="none",
        ))
        for identifier, actor, host in ((leased, renter, leaser), (other, stranger, stranger)):
            session.add(HypermeshLease(
                id=identifier, tenant_id=tenant, renter_user_id=uuid.UUID(actor["subject"]),
                host_org_id=host["org_id"], kind="p1_hardware", status="active",
                class_id="agx-large", device_id=device, reserved_hours=1,
                created_at=started, activated_at=started,
            ))
        session.add(HypermeshTicket(
            lease_id=leased, tenant_id=tenant, device_id=device,
            assigned_gateway_id=gateway, client_address="192.0.2.1", status="active",
            exp=now + timedelta(minutes=50), ticket="opaque-test-ticket",
        ))
        session.add_all([
            HypermeshGatewayMetric(tenant_id=tenant, lease_id=leased, gateway_id=wrong_gateway, recorded_at=now),
            HypermeshGatewayMetric(tenant_id=tenant, lease_id=other, gateway_id=gateway, recorded_at=now),
            HypermeshGatewayMetric(tenant_id=tenant, lease_id=None, gateway_id=gateway, recorded_at=now),
            HypermeshGatewayMetric(tenant_id=foreign["tenant_id"], lease_id=leased, gateway_id=gateway, recorded_at=now),
        ])

    for actor in (renter, leaser):
        res = await client.get(path, headers=headers(actor))
        assert res.status_code == 200, (actor["subject"], actor == renter, res.text)
        assert res.headers["cache-control"] == "no-store"
        result = res.json()
        assert result["host"]["status"] == "stale"
        assert result["gateway"] == {"status": "unknown", "observed_at": None, "counters": None}
        assert "opaque-test-ticket" not in res.text and str(device) not in res.text

    assert (await client.get(path.replace("hyperme.sh", "other.example"), headers=headers(renter))).status_code == 403
    for actor in (stranger, foreign):
        assert (await client.get(path, headers=headers(actor))).status_code == 404
    assert (await client.get(f"{BASE}/{other}/health", headers=headers(renter))).status_code == 404
    assert (await client.get(path, headers=_exchange_headers(tenant, purpose="renter"))).status_code == 200
    assert (await client.get(path, headers=_exchange_headers(foreign["tenant_id"], purpose="renter"))).status_code == 404
    assert (await client.get(path, headers=internal_settle_headers(tenant))).status_code == 404


    async with maker() as session, session.begin():
        session.add(HypermeshGatewayMetric(
            tenant_id=tenant, lease_id=leased, gateway_id=gateway, recorded_at=now,
            bytes_in=10, bytes_out=20, handshake_count=1,
        ))
    res = await client.get(path, headers=headers(renter))
    assert res.json()["gateway"]["counters"] == {"bytes_in": 10, "bytes_out": 20, "handshake_count": 1}

    async with maker() as session, session.begin():
        await session.execute(update(HypermeshTicket).where(HypermeshTicket.lease_id == leased).values(exp=started))
    assert (await client.get(path, headers=headers(renter))).status_code == 404
    async with maker() as session, session.begin():
        await session.execute(update(HypermeshTicket).where(HypermeshTicket.lease_id == leased).values(exp=now + timedelta(hours=1)))
        session.add(HypermeshRevokedTicket(tenant_id=tenant, lease_id=leased))
    assert (await client.get(path, headers=headers(leaser))).status_code == 404
