"""Public network health contract against the existing PostgreSQL fixture."""

import uuid
from datetime import UTC, datetime, timedelta

from prometheus_client import REGISTRY
from sqlalchemy import text, update

from hypermesh_service import middleware, public_network_health as health
from hypermesh_service.models import HypermeshDevice, HypermeshDeviceHealth
from hypermesh_service.seed import MARKETPLACE_TENANT_ID
from test_host_registration_postgres import account, headers, plane


async def test_public_network_health_scope_and_reporting_quorum(plane, monkeypatch, caplog):
    client, maker = plane
    app = client._transport.app
    app.include_router(health.router, prefix="/api/v1")
    app.add_middleware(middleware.HypermeshServiceDbMiddleware)
    monkeypatch.setattr(middleware, "get_session_maker", lambda: maker)
    path = health.PUBLIC_NETWORK_HEALTH_PATH
    marketplace = await account(maker, tenant_id=MARKETPLACE_TENANT_ID)
    foreign = await account(maker)
    now = datetime.now(UTC)
    old = now - timedelta(minutes=15)
    reporter = uuid.uuid4()

    def host(person, heartbeat, *, identifier=None, **overrides):
        identifier = identifier or uuid.uuid4()
        return HypermeshDevice(
            id=identifier, tenant_id=person["tenant_id"], host_org_id=person["org_id"],
            class_id="agx-large", serial=str(identifier), path_a={}, created_at=old,
            enrolled=True, last_heartbeat_at=heartbeat, path_b_state=overrides.pop("path_b_state", "uncertified"),
            loaded_instance_state="none", **({"sell_state": "selling"} | overrides),
        )

    async with maker() as session, session.begin():
        session.add_all([
            host(marketplace, old, identifier=reporter, sell_state="n/a"),
            host(marketplace, None),
            host(marketplace, now + timedelta(hours=1)),
            host(marketplace, now, sell_state="n/a"),
            host(marketplace, now, sell_state="selling", path_b_state="green",
                 observed_environment_hash="sha256:" + "a" * 64,
                 certified_environment_hash="sha256:" + "b" * 64, last_path_b_at=now),
            host(marketplace, now, sell_state="paused", path_b_state="green"),
            host(marketplace, now, archived_at=now),
            host(marketplace, now, admin_selling_hold=True),
            host(marketplace, now, lab=True),
            host(foreign, now),
            host(foreign, now),
            host(foreign, now),
        ])

    unknown = {"availability": "unknown", "freshness": "unknown", "observed_at": None}
    for request_headers in ({}, headers(foreign), {"X-Tenant-ID": str(foreign["tenant_id"])}):
        response = await client.get(path, headers=request_headers)
        assert response.status_code == 200, response.text
        assert response.json() == unknown

    for key in ("hosts", "tenant", "leases", "label", "telemetry", "network"):
        response = await client.get(path, params={key: "private-selector"})
        assert response.status_code == 400
        assert "private-selector" not in response.text

    async with maker() as session, session.begin():
        await session.execute(update(HypermeshDevice).where(
            HypermeshDevice.id == reporter,
        ).values(last_heartbeat_at=now, path_b_state="green"))

    response = await client.get(path, headers=headers(foreign))
    assert response.status_code == 200, response.text
    assert response.json() == {
        "availability": "available", "freshness": "fresh",
        "observed_at": now.replace(second=0, microsecond=0).isoformat().replace("+00:00", "Z"),
    }

    async with maker() as session, session.begin():
        session.add(HypermeshDeviceHealth(
            device_id=reporter, tenant_id=MARKETPLACE_TENANT_ID,
            received_at=now, last_sync_error_class="private-diagnostic",
        ))
    response = await client.get(path)
    assert response.json() == {
        "availability": "unavailable", "freshness": "fresh",
        "observed_at": now.replace(second=0, microsecond=0).isoformat().replace("+00:00", "Z"),
    }

    async with maker() as session, session.begin():
        await session.execute(update(HypermeshDevice).where(
            HypermeshDevice.id == reporter,
        ).values(last_heartbeat_at=old))
    assert (await client.get(path)).json() == unknown

    metric = "hypermesh_public_network_health_read_failures_total"
    before = REGISTRY.get_sample_value(metric)

    async def fail_read(session, *args, **kwargs):
        await session.execute(text("SELECT * FROM missing_public_health_relation"))

    monkeypatch.setattr(health, "hosts", fail_read)
    response = await client.get(path)
    assert response.status_code == 200
    assert response.json() == unknown
    assert REGISTRY.get_sample_value(metric) == before + 1
    assert "Public network health database read failed" in caplog.text
    assert "missing_public_health_relation" not in caplog.text
